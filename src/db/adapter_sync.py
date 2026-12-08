"""Sync, chat, user, and statistics operations mixin.

Handles chat/user upserts, sync status, gap detection, statistics,
and chat deletion. Organizational operations (pinned messages, forum topics,
chat folders, backup profiles, members, density) are in adapter_organize.py.
"""

import glob
import logging
import os
import shutil
from datetime import datetime
from typing import Any

from sqlalchemy import and_, delete, func, literal, or_, select, text

from .adapter import retry_on_locked
from .models import (
    AvatarHistory,
    Chat,
    ChatFolderMember,
    GapFillEmpty,
    Media,
    Message,
    MessageVersion,
    PushSubscription,
    Reaction,
    ReactionHistory,
    SyncStatus,
    User,
)

logger = logging.getLogger(__name__)

# Scoping inputs stored in the cached statistics blob, keyed by chat id. They
# let /api/stats compute a restricted viewer's figures from its own chats, and
# are never sent to a browser (their keys are chat ids).
PER_CHAT_MESSAGE_COUNTS_KEY = "per_chat_message_counts"
PER_CHAT_MEDIA_COUNTS_KEY = "per_chat_media_counts"
PER_CHAT_MEDIA_BYTES_KEY = "per_chat_media_bytes"
PER_CHAT_STATS_KEYS = (PER_CHAT_MESSAGE_COUNTS_KEY, PER_CHAT_MEDIA_COUNTS_KEY, PER_CHAT_MEDIA_BYTES_KEY)


class SyncMixin:
    """Mixin providing sync, chat, folder, and statistics operations.

    Assumes ``self.db_manager`` and ``self._is_sqlite`` are set by the host class.
    """

    # ========== Chat Operations ==========

    @staticmethod
    def _empty_user_identity(data: dict[str, Any]) -> bool:
        # A full Telegram snapshot of a deleted user has all three keys set
        # to empty values. A partial update can still clear an individual field.
        return all(key in data and not data[key] for key in ("first_name", "last_name", "username"))

    @classmethod
    def _keep_archived_identity(cls, data: dict[str, Any], update_set: dict[str, Any]) -> None:
        # A deleted account also arrives without a phone. Keep the archived
        # phone with the names; a snapshot that does carry a phone still sets it.
        # The explicit flag comes from Telethon's User.deleted; the all-empty
        # shape stays for callers that do not pass it.
        if data.get("account_deleted") or cls._empty_user_identity(data):
            for key in ("first_name", "last_name", "username"):
                update_set.pop(key, None)
            if not data.get("phone"):
                update_set.pop("phone", None)

    @staticmethod
    def _record_account_deletion(data: dict[str, Any], values: dict[str, Any], update_set: dict[str, Any], column) -> None:
        # account_deleted_at is set the first time a snapshot reports the
        # account deleted, then never cleared and never moved: a later snapshot
        # without the flag leaves it, and a later one with it keeps the first time.
        if data.get("account_deleted"):
            values["account_deleted_at"] = datetime.utcnow()
            update_set["account_deleted_at"] = func.coalesce(column, values["account_deleted_at"])

    @retry_on_locked()
    async def upsert_chat(self, chat_data: dict[str, Any]) -> int:
        """Insert or update a chat record.

        Only fields present in chat_data will be updated on conflict.
        This prevents the listener (which only provides basic fields)
        from overwriting is_forum/is_archived set by the backup.
        """
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        async with self.db_manager.async_session_factory() as session:
            values = {
                "id": chat_data["id"],
                "type": chat_data.get("type", "unknown"),
                "title": chat_data.get("title"),
                "username": chat_data.get("username"),
                "first_name": chat_data.get("first_name"),
                "last_name": chat_data.get("last_name"),
                "phone": chat_data.get("phone"),
                "description": chat_data.get("description"),
                "participants_count": chat_data.get("participants_count"),
                "is_forum": chat_data.get("is_forum", 0),
                "is_archived": chat_data.get("is_archived", 0),
                "account_deleted_at": None,
                "updated_at": datetime.utcnow(),
            }

            # Build update set from only the fields explicitly provided in chat_data.
            # This prevents partial upserts (e.g. from the listener) from resetting
            # is_forum/is_archived to their defaults.
            update_set = {
                "updated_at": datetime.utcnow(),
            }
            # Always update these basic metadata fields
            for field in (
                "type",
                "title",
                "username",
                "first_name",
                "last_name",
                "phone",
                "description",
                "participants_count",
            ):
                if field in chat_data:
                    update_set[field] = values[field]
            # Only a private chat describes a person, so only a private chat can
            # be the snapshot of a deleted Telegram account. A channel that
            # dropped its public username is not one.
            if chat_data.get("type") == "private":
                self._keep_archived_identity(chat_data, update_set)
                self._record_account_deletion(chat_data, values, update_set, Chat.account_deleted_at)
            # Every change of the recorded profile photo goes to avatar_history
            # (018), read before the upsert overwrites it. A missing chat row
            # counts as a stored None, so a new chat with no photo records nothing.
            avatar_changed = False
            if "avatar_photo_id" in chat_data:
                values["avatar_photo_id"] = chat_data["avatar_photo_id"]
                update_set["avatar_photo_id"] = chat_data["avatar_photo_id"]
                stored = (
                    await session.execute(select(Chat.avatar_photo_id).where(Chat.id == chat_data["id"]))
                ).first()
                avatar_changed = (stored[0] if stored else None) != chat_data["avatar_photo_id"]

            # Only update is_forum/is_archived if explicitly provided
            if "is_forum" in chat_data:
                update_set["is_forum"] = values["is_forum"]
            if "is_archived" in chat_data:
                update_set["is_archived"] = values["is_archived"]

            if self._is_sqlite:
                stmt = sqlite_insert(Chat).values(**values)
                stmt = stmt.on_conflict_do_update(index_elements=["id"], set_=update_set)
            else:
                stmt = pg_insert(Chat).values(**values)
                stmt = stmt.on_conflict_do_update(index_elements=["id"], set_=update_set)

            await session.execute(stmt)
            if avatar_changed:
                await self._record_avatar_sighting(session, chat_data["id"], chat_data["avatar_photo_id"])
            await session.commit()
            return chat_data["id"]

    async def _record_avatar_sighting(self, session, chat_id: int, photo_id: int | None) -> None:
        """Best-effort append of one avatar_history row in the caller's transaction.

        Runs in a SAVEPOINT so a failure here never aborts the chat upsert.
        """
        try:
            async with session.begin_nested():
                session.add(AvatarHistory(chat_id=chat_id, photo_id=photo_id, seen_at=datetime.utcnow()))
        except Exception as e:
            logger.warning("Could not record an avatar sighting (%s); chat update continues", type(e).__name__)

    async def get_chat_ids_with_avatar_history(self, chat_ids: list[int]) -> set[int]:
        """Which of ``chat_ids`` have any recorded avatar sighting (one query per page).

        A chat whose current photo id is NULL is a recorded removal only when it
        has history; otherwise nothing was ever recorded for it.
        """
        if not chat_ids:
            return set()
        async with self.db_manager.async_session_factory() as session:
            result = await session.execute(
                select(AvatarHistory.chat_id).where(AvatarHistory.chat_id.in_(chat_ids)).distinct()
            )
            return {row[0] for row in result}

    async def get_avatar_history(self, chat_id: int) -> list[dict[str, Any]]:
        """Every photo id seen for ``chat_id``, newest first. ``photo_id`` None is a
        removal; an empty list means nothing was recorded (not a removal)."""
        async with self.db_manager.async_session_factory() as session:
            result = await session.execute(
                select(AvatarHistory.photo_id, AvatarHistory.seen_at)
                .where(AvatarHistory.chat_id == chat_id)
                .order_by(AvatarHistory.seen_at.desc(), AvatarHistory.id.desc())
            )
            return [{"photo_id": row.photo_id, "seen_at": row.seen_at} for row in result]

    @staticmethod
    def _apply_folder_filter(stmt, folder_id=None, folder_ids=None):
        """Apply folder membership filter to a query statement (DRY helper)."""
        if folder_ids:
            normalized = sorted({int(fid) for fid in folder_ids})
            member_subq = select(ChatFolderMember.chat_id).where(
                ChatFolderMember.folder_id.in_(normalized)
            )
            return stmt.where(Chat.id.in_(member_subq))
        elif folder_id is not None:
            return stmt.join(
                ChatFolderMember,
                and_(ChatFolderMember.chat_id == Chat.id, ChatFolderMember.folder_id == folder_id),
            )
        return stmt

    async def get_chat_ids(self) -> set[int]:
        """Ids of every archived chat (cheap: no joins, no counts)."""
        async with self.db_manager.async_session_factory() as session:
            return {row[0] for row in await session.execute(select(Chat.id))}

    def _chat_search_match(self, chat, search: str):
        """The one chat search predicate, shared by the list and the count.

        Matches the title, the joined "first last" name and the username.
        A leading @ on the query is optional for a username.
        """
        full_name = func.trim(func.coalesce(chat.first_name, "") + literal(" ") + func.coalesce(chat.last_name, ""))
        handle = search.removeprefix("@") or search

        def pattern(value: str) -> str:
            escaped = value.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
            return f"%{escaped}%"

        return or_(
            chat.title.ilike(pattern(search), escape="\\"),
            full_name.ilike(pattern(search), escape="\\"),
            chat.username.ilike(pattern(handle), escape="\\"),
        )

    async def get_all_chats(
        self,
        limit: int = None,
        offset: int = 0,
        search: str = None,
        archived: bool | None = None,
        folder_id: int | None = None,
        folder_ids: list[int] | None = None,
    ) -> list[dict[str, Any]]:
        """Get chats with their last message date, with optional pagination and search.

        Args:
            limit: Maximum number of chats to return
            offset: Offset for pagination
            search: Optional search query (case-insensitive, matches the title, the joined
                "first last" name and the username; a leading @ on the username is optional)
            archived: If True, only archived chats; if False, only non-archived; if None, all
            folder_id: If set, only chats in this folder
            folder_ids: If set, chats in any of these folders (union)
        """
        async with self.db_manager.async_session_factory() as session:
            # Subquery for last message date
            subq = (
                select(Message.chat_id, func.max(Message.date).label("last_message_date"))
                .group_by(Message.chat_id)
                .subquery()
            )

            # v8.1: Correlated scalar subqueries for last message preview
            # Uses idx_messages_chat_date_desc index — O(1) per chat
            last_msg_text = (
                select(Message.text)
                .where(Message.chat_id == Chat.id)
                .order_by(Message.date.desc())
                .limit(1)
                .correlate(Chat)
                .scalar_subquery()
                .label("last_message_text")
            )
            last_msg_sender = (
                select(User.first_name)
                .select_from(Message.__table__.join(User.__table__, Message.sender_id == User.id))
                .where(Message.chat_id == Chat.id)
                .order_by(Message.date.desc())
                .limit(1)
                .correlate(Chat)
                .scalar_subquery()
                .label("last_message_sender")
            )
            _latest_msg_id = (
                select(Message.id)
                .where(Message.chat_id == Chat.id)
                .order_by(Message.date.desc())
                .limit(1)
                .correlate(Chat)
                .scalar_subquery()
            )
            last_msg_id = _latest_msg_id.label("last_message_id")
            # v8.1: Media type of the latest message (for "Photo", "Video" preview fallback)
            last_msg_media_type = (
                select(Media.type)
                .where(and_(Media.chat_id == Chat.id, Media.message_id == _latest_msg_id))
                .limit(1)
                .correlate(Chat)
                .scalar_subquery()
                .label("last_message_media_type")
            )

            stmt = select(
                Chat, subq.c.last_message_date, last_msg_text, last_msg_sender, last_msg_id, last_msg_media_type
            ).outerjoin(
                subq, Chat.id == subq.c.chat_id
            )

            # Filter by folder membership
            stmt = self._apply_folder_filter(stmt, folder_id, folder_ids)

            # Filter by archived status
            if archived is True:
                stmt = stmt.where(Chat.is_archived == 1)
            elif archived is False:
                stmt = stmt.where(or_(Chat.is_archived == 0, Chat.is_archived.is_(None)))

            # Apply search filter if provided
            if search:
                stmt = stmt.where(self._chat_search_match(Chat, search))

            # Order by last message date
            stmt = stmt.order_by(subq.c.last_message_date.is_(None), subq.c.last_message_date.desc())

            # Apply pagination if limit is specified
            if limit is not None:
                stmt = stmt.limit(limit).offset(offset)

            result = await session.execute(stmt)
            chats = []
            for row in result:
                chat_dict = {
                    "id": row.Chat.id,
                    "type": row.Chat.type,
                    "title": row.Chat.title,
                    "username": row.Chat.username,
                    "first_name": row.Chat.first_name,
                    "last_name": row.Chat.last_name,
                    "phone": row.Chat.phone,
                    "description": row.Chat.description,
                    "participants_count": row.Chat.participants_count,
                    "avatar_photo_id": row.Chat.avatar_photo_id,
                    "is_forum": row.Chat.is_forum,
                    "is_archived": row.Chat.is_archived,
                    "account_deleted_at": row.Chat.account_deleted_at,
                    "last_synced_message_id": row.Chat.last_synced_message_id,
                    "created_at": row.Chat.created_at,
                    "updated_at": row.Chat.updated_at,
                    "last_message_date": row.last_message_date,
                    "last_message_text": row.last_message_text,
                    "last_message_sender": row.last_message_sender,
                    "last_message_id": row.last_message_id,
                    "last_message_media_type": row.last_message_media_type,
                }
                chats.append(chat_dict)
            return chats

    async def get_chat_count(
        self,
        search: str = None,
        archived: bool | None = None,
        folder_id: int | None = None,
        folder_ids: list[int] | None = None,
    ) -> int:
        """Get total number of chats (fast count for pagination).

        Args:
            search: Optional search query to filter count
            archived: If True, only archived chats; if False, only non-archived; if None, all
            folder_id: If set, only chats in this folder
            folder_ids: If set, chats in any of these folders (union)
        """
        async with self.db_manager.async_session_factory() as session:
            stmt = select(func.count(Chat.id))

            stmt = self._apply_folder_filter(stmt, folder_id, folder_ids)

            if archived is True:
                stmt = stmt.where(Chat.is_archived == 1)
            elif archived is False:
                stmt = stmt.where(or_(Chat.is_archived == 0, Chat.is_archived.is_(None)))

            if search:
                stmt = stmt.where(self._chat_search_match(Chat, search))

            result = await session.execute(stmt)
            return result.scalar() or 0

    async def get_chat_by_id(self, chat_id: int) -> dict[str, Any] | None:
        """Get a single chat by ID."""
        async with self.db_manager.async_session_factory() as session:
            result = await session.execute(select(Chat).where(Chat.id == chat_id))
            chat = result.scalar_one_or_none()
            if not chat:
                return None
            return {
                "id": chat.id,
                "type": chat.type,
                "title": chat.title,
                "username": chat.username,
                "first_name": chat.first_name,
                "last_name": chat.last_name,
                "phone": chat.phone,
                "description": chat.description,
                "participants_count": chat.participants_count,
                "avatar_photo_id": chat.avatar_photo_id,
                "is_forum": chat.is_forum,
                "is_archived": chat.is_archived,
                "account_deleted_at": chat.account_deleted_at,
            }

    # ========== User Operations ==========

    async def upsert_user(self, user_data: dict[str, Any]) -> None:
        """Insert or update a user record.

        A snapshot of a deleted Telegram account carries no first name, last
        name or username. That snapshot keeps the archived identity instead of
        erasing it; a snapshot that carries a phone still refreshes the phone.
        ``account_deleted`` (Telethon's ``User.deleted``) keeps the identity too,
        and sets ``account_deleted_at`` the first time it is true.
        """
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        async with self.db_manager.async_session_factory() as session:
            values = {
                "id": user_data["id"],
                "username": user_data.get("username"),
                "first_name": user_data.get("first_name"),
                "last_name": user_data.get("last_name"),
                "phone": user_data.get("phone"),
                "is_bot": 1 if user_data.get("is_bot") else 0,
                "updated_at": datetime.utcnow(),
            }
            # The deletion time must be in the inserted values before the
            # statement is built, or a user first seen deleted is never stamped.
            deletion_set: dict[str, Any] = {}
            self._record_account_deletion(user_data, values, deletion_set, User.account_deleted_at)

            if self._is_sqlite:
                stmt = sqlite_insert(User).values(**values)
            else:
                stmt = pg_insert(User).values(**values)

            update_set = {
                "username": stmt.excluded.username,
                "first_name": stmt.excluded.first_name,
                "last_name": stmt.excluded.last_name,
                "phone": stmt.excluded.phone,
                "is_bot": stmt.excluded.is_bot,
                "updated_at": datetime.utcnow(),
            }
            update_set.update(deletion_set)
            self._keep_archived_identity(user_data, update_set)
            stmt = stmt.on_conflict_do_update(index_elements=["id"], set_=update_set)

            await session.execute(stmt)
            await session.commit()

    async def get_user_by_id(self, user_id: int) -> dict[str, Any] | None:
        """Get a user by ID."""
        async with self.db_manager.async_session_factory() as session:
            result = await session.execute(select(User).where(User.id == user_id))
            user = result.scalar_one_or_none()
            if not user:
                return None
            return {
                "id": user.id,
                "username": user.username,
                "first_name": user.first_name,
                "last_name": user.last_name,
                "phone": user.phone,
                "is_bot": user.is_bot,
                "account_deleted_at": user.account_deleted_at,
            }

    async def attach_sender_deletions(self, messages: list[dict[str, Any]]) -> None:
        """Add ``sender_account_deleted_at`` to message rows, from the senders' rows.

        The message queries that join the users table carry the field themselves.
        This fills it in for rows whose query did not select it (the pinned
        messages), so every message the API serves names a deleted sender the
        same way.
        """
        sender_ids = {msg.get("sender_id") for msg in messages if msg.get("sender_id") is not None}
        deletions: dict[int, datetime | None] = {}
        if sender_ids:
            async with self.db_manager.async_session_factory() as session:
                rows = await session.execute(
                    select(User.id, User.account_deleted_at).where(User.id.in_(sender_ids))
                )
                deletions = {row.id: row.account_deleted_at for row in rows}
        for msg in messages:
            msg["sender_account_deleted_at"] = deletions.get(msg.get("sender_id"))

    # ========== Sync Status Operations ==========

    @retry_on_locked()
    async def update_sync_status(self, chat_id: int, last_message_id: int, message_count: int) -> None:
        """Update sync status for a chat using atomic upsert."""
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        async with self.db_manager.async_session_factory() as session:
            now = datetime.utcnow()
            values = {
                "chat_id": chat_id,
                "last_message_id": last_message_id,
                "last_sync_date": now,
                "message_count": message_count,
            }

            if self._is_sqlite:
                stmt = sqlite_insert(SyncStatus).values(**values)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["chat_id"],
                    set_={
                        # High-water mark: the backup reads it as min_id for the next
                        # incremental pass, so it must never move backwards (importing
                        # an older export supplies a smaller max id).
                        "last_message_id": func.max(SyncStatus.last_message_id, stmt.excluded.last_message_id),
                        "last_sync_date": stmt.excluded.last_sync_date,
                        "message_count": SyncStatus.message_count + stmt.excluded.message_count,
                    },
                )
            else:
                stmt = pg_insert(SyncStatus).values(**values)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["chat_id"],
                    set_={
                        # Same high-water clamp; PostgreSQL spells two-argument max GREATEST
                        "last_message_id": func.greatest(SyncStatus.last_message_id, stmt.excluded.last_message_id),
                        "last_sync_date": stmt.excluded.last_sync_date,
                        "message_count": SyncStatus.message_count + stmt.excluded.message_count,
                    },
                )

            await session.execute(stmt)
            await session.commit()

    async def get_full_sync_rotation(self) -> dict[int, tuple[int | None, datetime | None]]:
        """``{chat_id: (full_sync_cursor, full_sync_completed_at)}`` for SYNC_DELETIONS_EDITS_OLDER_PER_RUN.

        Every sync_status row; the caller keeps the chats its run backs up. A
        chat with no row has never started a pass.
        """
        async with self.db_manager.async_session_factory() as session:
            stmt = select(SyncStatus.chat_id, SyncStatus.full_sync_cursor, SyncStatus.full_sync_completed_at)
            result = await session.execute(stmt)
            return {row.chat_id: (row.full_sync_cursor, row.full_sync_completed_at) for row in result}

    @retry_on_locked()
    async def save_full_sync_progress(
        self, chat_id: int, *, cursor: int | None, completed_at: datetime | None = None
    ) -> None:
        """Move the rotating full pass of one chat.

        With ``completed_at`` None the pass is still running: ``cursor`` is the
        lowest id it has checked, and the completion time stays as it is. With
        ``completed_at`` set the pass reached the oldest message: it is recorded
        and the cursor goes back to None, so the next pass starts at the top.
        Upserts, so a chat archived before it had a sync_status row (an import)
        gets one with the same zero counters a first backup would write; the
        backup reads a zero last_message_id exactly like a missing row.
        """
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        async with self.db_manager.async_session_factory() as session:
            values = {
                "chat_id": chat_id,
                "last_message_id": 0,
                "message_count": 0,
                "full_sync_cursor": None if completed_at is not None else cursor,
                "full_sync_completed_at": completed_at,
            }
            insert = sqlite_insert if self._is_sqlite else pg_insert
            stmt = insert(SyncStatus).values(**values)
            set_ = {"full_sync_cursor": stmt.excluded.full_sync_cursor}
            if completed_at is not None:
                set_["full_sync_completed_at"] = stmt.excluded.full_sync_completed_at
            stmt = stmt.on_conflict_do_update(index_elements=["chat_id"], set_=set_)
            await session.execute(stmt)
            await session.commit()

    # ========== Gap Detection ==========

    async def detect_message_gaps(self, chat_id: int, threshold: int = 50) -> list[tuple[int, int, int]]:
        """Detect gaps in message ID sequences for a chat.

        Finds consecutive message IDs where the jump between them exceeds
        the threshold. Small gaps are normal (deleted/service messages) —
        large gaps indicate backup failures.

        Returns list of (gap_start_id, gap_end_id, gap_size) tuples.
        """
        async with self.db_manager.async_session_factory() as session:
            query = text("""
                WITH ordered AS (
                    SELECT id, LAG(id) OVER (ORDER BY id) AS prev_id
                    FROM messages
                    WHERE chat_id = :chat_id
                )
                SELECT prev_id AS gap_start,
                       id AS gap_end,
                       id - prev_id AS gap_size
                FROM ordered
                WHERE prev_id IS NOT NULL
                  AND id - prev_id > :threshold
                ORDER BY gap_start
            """)
            result = await session.execute(query, {"chat_id": chat_id, "threshold": threshold})
            return [(row.gap_start, row.gap_end, row.gap_size) for row in result]

    async def get_empty_gaps(self, chat_id: int) -> set[tuple[int, int]]:
        """(gap_start, gap_end) pairs of this chat that gap-fill already found empty."""
        async with self.db_manager.async_session_factory() as session:
            stmt = select(GapFillEmpty.gap_start, GapFillEmpty.gap_end).where(GapFillEmpty.chat_id == chat_id)
            result = await session.execute(stmt)
            return {(row.gap_start, row.gap_end) for row in result}

    @retry_on_locked()
    async def mark_gap_empty(self, chat_id: int, gap_start: int, gap_end: int) -> None:
        """Remember that a clean fetch of this exact gap returned no messages."""
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        insert = sqlite_insert if self._is_sqlite else pg_insert
        values = {"chat_id": chat_id, "gap_start": gap_start, "gap_end": gap_end, "checked_at": datetime.utcnow()}
        async with self.db_manager.async_session_factory() as session:
            await session.execute(insert(GapFillEmpty).values(**values).on_conflict_do_nothing())
            await session.commit()

    async def get_chats_with_messages(self) -> list[int]:
        """Get all chat IDs that have at least one message."""
        async with self.db_manager.async_session_factory() as session:
            stmt = select(Message.chat_id).distinct()
            result = await session.execute(stmt)
            return [row[0] for row in result]

    # ========== Statistics ==========

    async def get_visible_media_bytes(self, chat_ids: set[int]) -> int:
        """Size of the distinct downloaded files held by the given chats.

        The archive stores one blob per (content_hash, file_name) and links it
        into every chat that holds it, so a file reposted across the viewer's
        chats counts once. Rows with no content hash cannot be matched to a blob
        and count for themselves. A viewer's blobs are a subset of the archive's,
        so this never exceeds the archive-wide figure.
        """
        if not chat_ids:
            return 0
        blobs: dict[tuple[str, str | None], int] = {}
        unhashed = 0
        async with self.db_manager.async_session_factory() as session:
            result = await session.stream(
                select(
                    Media.content_hash,
                    Media.file_name,
                    func.coalesce(Media.file_size, 0),
                ).where(Media.downloaded == 1, Media.chat_id.in_(chat_ids))
            )
            async for content_hash, file_name, size in result:
                if content_hash:
                    key = (content_hash, file_name)
                    blobs[key] = max(blobs.get(key, 0), int(size))
                else:
                    unhashed += int(size)
        return unhashed + sum(blobs.values())

    async def get_statistics(self) -> dict[str, Any]:
        """Get statistics - alias for get_cached_statistics for backwards compatibility."""
        return await self.get_cached_statistics()

    async def get_cached_statistics(self) -> dict[str, Any]:
        """Get cached statistics (fast, no expensive queries)."""
        # Get cached stats from metadata
        cached_stats = await self.get_metadata("cached_stats")
        stats_calculated_at = await self.get_metadata("stats_calculated_at")
        last_backup_time = await self.get_metadata("last_backup_time")

        result = {
            "chats": 0,
            "messages": 0,
            "media_files": 0,
            "total_size_mb": 0,
            "stats_calculated_at": stats_calculated_at,
        }

        if cached_stats:
            import json

            try:
                result.update(json.loads(cached_stats))
            except (json.JSONDecodeError, TypeError):
                pass

        if last_backup_time:
            result["last_backup_time"] = last_backup_time
            result["last_backup_time_source"] = "metadata"

        return result

    async def calculate_and_store_statistics(self, storage_path: str | None = None) -> dict[str, Any]:
        """Calculate statistics and store in metadata (expensive, run daily).

        When ``storage_path`` is given, total media size reflects actual on-disk
        usage (``du`` semantics) via ``compute_directory_size`` so the figure
        tracks real disk consumption. The filesystem walk is a blocking scan, so
        it runs off the event loop (``asyncio.to_thread``) and outside the DB
        session. If the path is missing/unmounted (``du`` is 0 while media rows
        exist), or no path is given, it falls back to the DB snapshot
        ``SUM(media.file_size WHERE downloaded=1)``.
        """
        import asyncio
        import json
        from datetime import datetime

        from ..message_utils import compute_directory_size

        async with self.db_manager.async_session_factory() as session:
            logger.info("Calculating statistics (this may take a while)...")

            # Chat count
            chat_count = await session.execute(select(func.count(Chat.id)))
            chat_count = chat_count.scalar() or 0

            # Message count
            msg_count = await session.execute(select(func.count()).select_from(Message))
            msg_count = msg_count.scalar() or 0

            # Downloaded media, count and bytes per chat, in one scan. The archive-
            # wide totals are summed from the same rows (rows without a chat id
            # still count), and the per-chat maps let a restricted viewer's media
            # figures come from its own chats. Bytes are the DB file sizes
            # (logical), which is also the fallback when on-disk usage is
            # unavailable (e.g. the backup volume is not mounted yet).
            media_rows = await session.execute(
                select(
                    Media.chat_id,
                    func.count(Media.id).label("media_count"),
                    func.coalesce(func.sum(Media.file_size), 0).label("media_bytes"),
                )
                .where(Media.downloaded == 1)
                .group_by(Media.chat_id)
            )
            media_count = 0
            db_total_size = 0
            per_chat_media_counts: dict[str, int] = {}
            per_chat_media_bytes: dict[str, int] = {}
            for row in media_rows:
                media_count += int(row.media_count)
                db_total_size += int(row.media_bytes)
                if row.chat_id is not None:
                    per_chat_media_counts[str(row.chat_id)] = int(row.media_count)
                    per_chat_media_bytes[str(row.chat_id)] = int(row.media_bytes)

            # Per-chat statistics
            chat_stats_query = select(Message.chat_id, func.count(Message.id).label("message_count")).group_by(
                Message.chat_id
            )
            chat_stats_result = await session.execute(chat_stats_query)
            per_chat_stats = {row.chat_id: row.message_count for row in chat_stats_result}

        # Total media size: prefer actual on-disk usage. Run the blocking walk off
        # the event loop and after the session is closed so it never stalls other
        # requests or pins a DB connection.
        if storage_path is not None:
            total_size = await asyncio.to_thread(compute_directory_size, storage_path)
            if total_size == 0 and media_count > 0:
                # Path missing/unmounted: don't cache a spurious 0 over the last good value.
                logger.warning("On-disk storage size is 0 while media exists; using DB snapshot for storage stat")
                total_size = db_total_size
        else:
            total_size = db_total_size

        stats = {
            "chats": int(chat_count),
            "messages": int(msg_count),
            "media_files": int(media_count),
            "total_size_mb": float(round(total_size / (1024 * 1024), 2)),
            PER_CHAT_MESSAGE_COUNTS_KEY: {int(k): int(v) for k, v in per_chat_stats.items()},
            PER_CHAT_MEDIA_COUNTS_KEY: per_chat_media_counts,
            PER_CHAT_MEDIA_BYTES_KEY: per_chat_media_bytes,
        }

        logger.info(f"Statistics calculated: {chat_count} chats, {msg_count} messages, {media_count} media files")

        # Store in metadata
        await self.set_metadata("cached_stats", json.dumps(stats))
        await self.set_metadata("stats_calculated_at", datetime.utcnow().isoformat())

        return stats

    # ========== Delete Operations ==========

    async def delete_chat_and_related_data(self, chat_id: int, media_base_path: str = None) -> None:
        """Delete a chat and all related data.

        Rows first, files second. The chat's media folder is removed only when
        no media row still uses it, counted after this chat's rows are gone: a
        legacy row of another id form of the chat can still name a file there.
        The folder holds links into ``_shared``; those are removed with it,
        never the shared files themselves.
        """
        async with self.db_manager.async_session_factory() as session:
            # Delete previous versions
            await session.execute(delete(MessageVersion).where(MessageVersion.chat_id == chat_id))
            # Delete media records
            await session.execute(delete(Media).where(Media.chat_id == chat_id))
            # Delete reactions and their history
            await session.execute(delete(ReactionHistory).where(ReactionHistory.chat_id == chat_id))
            await session.execute(delete(Reaction).where(Reaction.chat_id == chat_id))
            # Delete messages
            await session.execute(delete(Message).where(Message.chat_id == chat_id))
            # Delete sync status
            await session.execute(delete(SyncStatus).where(SyncStatus.chat_id == chat_id))
            # Delete chat
            await session.execute(delete(Chat).where(Chat.id == chat_id))
            # Chat-scoped push subscriptions would otherwise outlive their chat and
            # keep a dangling id; global subscriptions (chat_id NULL) are untouched.
            await session.execute(delete(PushSubscription).where(PushSubscription.chat_id == chat_id))

            await session.commit()
            logger.info(f"Deleted chat {chat_id} and all related data from database")

        # Delete physical files
        if media_base_path and os.path.exists(media_base_path):
            chat_media_dir = os.path.join(media_base_path, str(chat_id))
            still_used = 0
            if os.path.exists(chat_media_dir):
                folder_prefixes = {
                    os.path.join(media_base_path, str(chat_id)) + os.sep,
                    os.path.join(os.path.abspath(media_base_path), str(chat_id)) + os.sep,
                    f"{chat_id}/",
                }
                try:
                    still_used = await self.count_media_rows_in_folder(chat_id, folder_prefixes)
                except Exception as e:
                    # Unknown means in use: a folder is never removed on doubt.
                    logger.error(f"Could not count the rows still using the chat's media folder: {type(e).__name__}")
                    still_used = 1
                if still_used:
                    logger.info(f"Kept the chat's media folder: {still_used} media row(s) still use it")
            if os.path.exists(chat_media_dir) and not still_used:
                try:
                    shutil.rmtree(chat_media_dir)
                    logger.info(f"Deleted media folder: {chat_media_dir}")
                except Exception as e:
                    logger.error(f"Failed to delete media folder {chat_media_dir}: {e}")

            for avatar_type in ["chats", "users"]:
                avatar_pattern = os.path.join(media_base_path, "avatars", avatar_type, f"{chat_id}_*.jpg")
                avatar_files = glob.glob(avatar_pattern)

                # Legacy fallback: remove old <chat_id>.jpg files as well
                legacy_avatar = os.path.join(media_base_path, "avatars", avatar_type, f"{chat_id}.jpg")
                if os.path.exists(legacy_avatar):
                    avatar_files.append(legacy_avatar)
                for avatar_file in avatar_files:
                    try:
                        os.remove(avatar_file)
                        logger.info(f"Deleted avatar file: {avatar_file}")
                    except Exception as e:
                        logger.error(f"Failed to delete avatar {avatar_file}: {e}")

