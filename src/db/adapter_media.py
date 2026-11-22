"""Media and reaction database operations mixin.

Handles insert, query, update, delete for media files and message reactions.
"""

import logging
from datetime import datetime
from typing import Any

from sqlalchemy import and_, delete, func, insert, or_, select, text, update

from ..message_utils import stored_media_file_id, utcnow_naive
from .adapter import _strip_tz, retry_on_locked
from .models import Media, MediaVersion, Message, Reaction, User

logger = logging.getLogger(__name__)


class MediaMixin:
    """Mixin providing media and reaction operations.

    Assumes ``self.db_manager`` and ``self._is_sqlite`` are set by the host class.
    """

    async def insert_media(self, media_data: dict[str, Any]) -> str | None:
        """Insert (or upsert) a media file record; the id written, or None.

        A row that names its file (``telegram_file_id``) is written only where
        that file belongs, checked in the same transaction as the write
        (``_media_write_allowed``): a download that was still running when an
        edit replaced the media never lands in the new media's row; it is kept
        with the earlier media instead. None means nothing was written to the
        message's current media.
        """
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        async with self.db_manager.async_session_factory() as session:
            if media_data.get("telegram_file_id") is not None and not await self._media_write_allowed(
                session, media_data
            ):
                await session.commit()
                return None
            values = {
                "id": media_data["id"],
                "message_id": media_data.get("message_id"),
                "chat_id": media_data.get("chat_id"),
                "type": media_data["type"],
                "file_name": media_data.get("file_name"),
                "file_path": media_data.get("file_path"),
                "file_size": media_data.get("file_size"),
                "mime_type": media_data.get("mime_type"),
                "width": media_data.get("width"),
                "height": media_data.get("height"),
                "duration": media_data.get("duration"),
                "downloaded": 1 if media_data.get("downloaded") else 0,
                "download_date": media_data.get("download_date"),
                # Why a not-downloaded row will not download on its own; any
                # download outcome rewrites it (a success clears it to NULL).
                "skip_reason": media_data.get("skip_reason"),
                "telegram_file_id": media_data.get("telegram_file_id"),
            }

            stmt = sqlite_insert(Media).values(**values) if self._is_sqlite else pg_insert(Media).values(**values)
            # Every column is the writer's observation, except the file's
            # identity: a writer that does not know it leaves the stored one.
            set_ = dict(values)
            set_["telegram_file_id"] = func.coalesce(stmt.excluded.telegram_file_id, Media.telegram_file_id)
            stmt = stmt.on_conflict_do_update(index_elements=["id"], set_=set_)

            await session.execute(stmt)
            await session.commit()
            return media_data["id"]

    async def _media_write_allowed(self, session, media_data: dict[str, Any]) -> bool:
        """Whether a media row that names its file may be written under its id.

        The caller read the message before an edit may have replaced its media
        (``keep_replaced_media``): the row under that id then holds the new
        file's identity, and the file this write brings belongs to the earlier
        media. So the file decides:

        - the row under the id holds this file, or an unknown one: write;
        - the row holds another file: nothing is written to it, and a
          downloaded file is kept as an earlier media of the message
          (``_keep_late_download``), so a file the archive read is never
          forgotten;
        - no row under the id, but the message's current media holds another
          known file: the same, it is kept as an earlier media;
        - otherwise (no media yet, or the same file under another type's id): write.
        """
        file_id = str(media_data["telegram_file_id"])
        chat_id = media_data.get("chat_id")
        message_id = media_data.get("message_id")
        message = None
        if chat_id is not None and message_id is not None:
            # The lock keep_replaced_media takes: the check below and the write
            # after it cannot interleave with a replacement.
            message = await self._load_message_for_update(session, chat_id, message_id)
        row = (
            await session.execute(
                select(Media.telegram_file_id, Media.file_name).where(Media.id == media_data["id"])
            )
        ).first()
        if row is not None:
            stored = stored_media_file_id(row.telegram_file_id, row.file_name)
            if stored is None or stored == file_id:
                return True
        else:
            if message is None:
                return True
            current = (
                await session.execute(
                    select(Media.telegram_file_id, Media.file_name).where(
                        and_(Media.chat_id == chat_id, Media.message_id == message_id)
                    )
                )
            ).all()
            known = {stored_media_file_id(r.telegram_file_id, r.file_name) for r in current} - {None}
            if not known or file_id in known:
                return True
        logger.debug("Media changed while it was downloading; the current media is left as it is")
        await self._keep_late_download(session, media_data, message)
        return False

    async def _keep_late_download(self, session, media_data: dict[str, Any], message: Message | None) -> None:
        """Keep a downloaded file as an earlier media when the message's current media is another file.

        A version of this file with no file of its own (kept while its download
        was still running) is filled; otherwise a new version is added, dated
        by ``version_date`` (when that media was current, as the read saw it) or
        the message's send time, and named by ``version_source``. A write that
        downloaded nothing keeps nothing.
        """
        if not media_data.get("downloaded") or message is None:
            return
        file_id = str(media_data["telegram_file_id"])
        versions = (
            (
                await session.execute(
                    select(MediaVersion)
                    .where(
                        and_(
                            MediaVersion.chat_id == message.chat_id,
                            MediaVersion.message_id == message.id,
                            MediaVersion.telegram_file_id == file_id,
                        )
                    )
                    .order_by(MediaVersion.id)
                )
            )
            .scalars()
            .all()
        )
        if any(version.downloaded for version in versions):
            return
        if versions:
            await self._fill_media_version_file(session, versions[0].id, media_data)
            return
        now = utcnow_naive()
        await session.execute(
            insert(MediaVersion).values(
                chat_id=message.chat_id,
                message_id=message.id,
                media_id=media_data["id"],
                type=media_data.get("type"),
                telegram_file_id=file_id,
                file_path=media_data.get("file_path"),
                file_name=media_data.get("file_name"),
                file_size=media_data.get("file_size"),
                mime_type=media_data.get("mime_type"),
                width=media_data.get("width"),
                height=media_data.get("height"),
                duration=media_data.get("duration"),
                content_hash=media_data.get("content_hash"),
                downloaded=1,
                download_date=media_data.get("download_date"),
                first_seen=now,
                date=_strip_tz(media_data.get("version_date")) or _strip_tz(message.date),
                captured_at=now,
                source=media_data.get("version_source"),
            )
        )
        logger.debug("Kept a late download as an earlier media")

    @staticmethod
    async def _fill_media_version_file(session, version_id: int, media_data: dict[str, Any]) -> None:
        """Give a kept media version the file a late download fetched for it.

        Only a version with no file (kept while its download was still running)
        is filled. Each value falls back to what the version holds.
        """
        values: dict[str, Any] = {"downloaded": 1}
        for column in (
            "file_path",
            "file_name",
            "file_size",
            "mime_type",
            "width",
            "height",
            "duration",
            "content_hash",
            "download_date",
        ):
            if media_data.get(column) is not None:
                values[column] = media_data[column]
        await session.execute(
            update(MediaVersion)
            .where(and_(MediaVersion.id == version_id, MediaVersion.downloaded == 0))
            .values(**values)
        )
        logger.debug("Filled the file of an earlier media")

    @staticmethod
    def _shows_replacing_edit(message: Message, edit_date: datetime | None, edit_hide: int | bool | None) -> bool:
        """True when a read shows an edit that can have replaced the media.

        Telegram moves a message's edit date when its photo or file is swapped,
        and shows that edit. So the read must carry an edit date, not hidden (a
        hidden edit is a reaction), and not older than the archived edit. The
        same date is allowed: the date has one-second resolution and a bot can
        edit twice within one second. A read without this evidence replaces
        nothing, whatever id it carries.
        """
        read = _strip_tz(edit_date)
        if read is None or edit_hide:
            return False
        archived = _strip_tz(message.edit_date)
        return archived is None or read >= archived

    @staticmethod
    def _current_media_row(rows: list[Media], media_type: str | None) -> Media | None:
        """The message's current media row: the one of the read's type, else the downloaded one, else the lowest id."""
        if not rows:
            return None
        for row in rows:
            if media_type and row.type == media_type:
                return row
        return sorted(rows, key=lambda row: (-(row.downloaded or 0), row.id))[0]

    async def _replacement_candidate(self, session, chat_id: int, message_id: int, media_type: str | None, file_id: str):
        """The current media row when it holds another known file than ``file_id``, else None."""
        rows = (
            (
                await session.execute(
                    select(Media)
                    .where(and_(Media.chat_id == chat_id, Media.message_id == message_id))
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        row = self._current_media_row(list(rows), media_type)
        if row is None:
            return None
        stored = stored_media_file_id(row.telegram_file_id, row.file_name)
        if stored is None or stored == file_id:
            return None
        return row

    @retry_on_locked()
    async def keep_replaced_media(
        self,
        chat_id: int,
        message_id: int,
        media_type: str | None,
        telegram_file_id: str | None,
        *,
        source: str | None,
        edit_date: datetime | None,
        edit_hide: int | bool | None,
    ) -> bool:
        """Keep the message's media as an earlier version when an edit replaced the file; True when it did.

        ``telegram_file_id`` is the id of the photo or document the message
        carries now (``media_file_id``). When the current media row holds a
        different known id and the read shows an edit that can have made the
        change (``_shows_replacing_edit``), in one transaction under the
        message's row lock:

        1. the message's text as it was is kept as a ``message_versions`` row
           (a no-op when that version is already there), dated like the media;
        2. the media row's file and what is known about it are copied to
           ``media_versions`` with the id the row had and its ``created_at`` as
           ``first_seen``;
        3. the media row takes the new file's identity, with every file value
           cleared and ``downloaded=0``, and the id the writers mint for the
           new type when the type changed. The caller downloads the new file
           into it under the usual rules.

        A second path that sees the same edit finds the new identity and
        replaces nothing. Link previews are never compared: the fork keeps no
        media row for them.
        """
        if telegram_file_id is None:
            return False
        file_id = str(telegram_file_id)
        # Lock-free first look: a re-read of unchanged media pays no write lock.
        async with self.db_manager.async_session_factory() as session:
            if await self._replacement_candidate(session, chat_id, message_id, media_type, file_id) is None:
                return False

        async with self.db_manager.async_session_factory() as session:
            message = await self._load_message_for_update(session, chat_id, message_id)
            if message is None:
                return False
            row = await self._replacement_candidate(session, chat_id, message_id, media_type, file_id)
            if row is None:
                return False
            if not self._shows_replacing_edit(message, edit_date, edit_hide):
                logger.debug("Media replacement refused: the read shows no edit that replaced it")
                return False

            date = self._message_version_date(message)
            await self._record_superseded_version(session, message, source)
            new_type = media_type or row.type
            new_id = row.id
            if new_type != row.type:
                minted = f"{chat_id}_{message_id}_{new_type}"
                taken = (await session.execute(select(Media.id).where(Media.id == minted))).first()
                if taken is None:
                    new_id = minted
            now = utcnow_naive()
            await session.execute(
                insert(MediaVersion).values(
                    chat_id=chat_id,
                    message_id=message_id,
                    media_id=row.id,
                    type=row.type,
                    telegram_file_id=stored_media_file_id(row.telegram_file_id, row.file_name),
                    file_path=row.file_path,
                    file_name=row.file_name,
                    file_size=row.file_size,
                    mime_type=row.mime_type,
                    width=row.width,
                    height=row.height,
                    duration=row.duration,
                    content_hash=row.content_hash,
                    downloaded=row.downloaded or 0,
                    download_date=row.download_date,
                    skip_reason=row.skip_reason,
                    first_seen=row.created_at,
                    date=date,
                    captured_at=now,
                    source=source,
                )
            )
            await session.execute(
                update(Media)
                .where(Media.id == row.id)
                .values(
                    id=new_id,
                    type=new_type,
                    telegram_file_id=file_id,
                    file_path=None,
                    file_name=None,
                    file_size=None,
                    mime_type=None,
                    width=None,
                    height=None,
                    duration=None,
                    content_hash=None,
                    downloaded=0,
                    skip_reason=None,
                    download_date=None,
                    created_at=now,
                )
            )
            await session.commit()
            logger.debug("Kept replaced media as a version")
            return True

    async def reconcile_media_skip_reasons(self, max_size_bytes: int, filters_active: bool) -> dict[str, int]:
        """Re-derive size and filter skip reasons from the current settings.

        Rows written before skip reasons existed are classified, and rows a
        relaxed setting now covers are un-marked, so raising MAX_MEDIA_SIZE_MB
        or clearing the media filter stops the viewer from calling them
        skipped. "unavailable" (confirmed gone from Telegram) is never touched
        here, and a downloaded row never keeps a reason.
        """
        oversize = Media.file_size > max_size_bytes
        statements = {
            "stale": update(Media).where(Media.downloaded == 1, Media.skip_reason.is_not(None)),
            "cleared": update(Media).where(
                Media.skip_reason == "oversize", or_(Media.file_size.is_(None), ~oversize)
            ),
        }
        if not filters_active:
            statements["unfiltered"] = update(Media).where(Media.skip_reason == "filtered")
        # Last, so a row un-marked above (a filter turned off) that is still over
        # the cap is classified in this same pass rather than one run later.
        statements["oversize"] = update(Media).where(Media.downloaded == 0, Media.skip_reason.is_(None), oversize)
        counts: dict[str, int] = {}
        async with self.db_manager.async_session_factory() as session:
            for name, stmt in statements.items():
                reason = "oversize" if name == "oversize" else None
                result = await session.execute(stmt.values(skip_reason=reason))
                counts[name] = result.rowcount or 0
            await session.commit()
        return counts

    async def mark_media_unavailable(self, chat_id: int, message_ids: list[int]) -> int:
        """Record that these not-downloaded rows can never be fetched (gone from Telegram)."""
        if not message_ids:
            return 0
        async with self.db_manager.async_session_factory() as session:
            result = await session.execute(
                update(Media)
                .where(Media.chat_id == chat_id, Media.message_id.in_(message_ids), Media.downloaded == 0)
                .values(skip_reason="unavailable")
            )
            await session.commit()
            return result.rowcount or 0

    async def get_media_for_chat(self, chat_id: int) -> list[dict[str, Any]]:
        """
        Get all media records for a specific chat.

        Args:
            chat_id: Chat identifier

        Returns:
            List of media records with file paths and metadata
        """
        async with self.db_manager.async_session_factory() as session:
            stmt = select(Media).where(Media.chat_id == chat_id)
            result = await session.execute(stmt)
            media_records = result.scalars().all()
            # The earlier media edits replaced, listed with "version": True so the
            # cleanup that deletes the chat's files deletes theirs too;
            # delete_media_for_chat removes their rows as well.
            version_records = (
                (await session.execute(select(MediaVersion).where(MediaVersion.chat_id == chat_id))).scalars().all()
            )

            records = [
                {
                    "id": m.id,
                    "message_id": m.message_id,
                    "chat_id": m.chat_id,
                    "type": m.type,
                    "file_path": m.file_path,
                    "file_size": m.file_size,
                    "downloaded": m.downloaded,
                }
                for m in media_records
            ]
            records += [
                {
                    "id": v.media_id,
                    "message_id": v.message_id,
                    "chat_id": v.chat_id,
                    "type": v.type,
                    "file_path": v.file_path,
                    "file_size": v.file_size,
                    "downloaded": v.downloaded,
                    "version": True,
                }
                for v in version_records
            ]
            return records

    async def delete_media_for_chat(self, chat_id: int) -> int:
        """
        Delete all media records for a specific chat.
        Does not delete message records or the chat itself.

        Args:
            chat_id: Chat identifier

        Returns:
            Number of media records deleted
        """
        async with self.db_manager.async_session_factory() as session:
            # The earlier media edits replaced go with the chat's media.
            await session.execute(delete(MediaVersion).where(MediaVersion.chat_id == chat_id))
            stmt = delete(Media).where(Media.chat_id == chat_id)
            result = await session.execute(stmt)
            await session.commit()
            return result.rowcount

    async def get_media_for_verification(self) -> list[dict[str, Any]]:
        """
        Get all media records that should have files on disk.
        Used by VERIFY_MEDIA to check for missing/corrupted files.

        Returns media where downloaded=1 OR file_path is not null.
        """
        async with self.db_manager.async_session_factory() as session:
            stmt = (
                select(Media)
                .where(or_(Media.downloaded == 1, Media.file_path.isnot(None)))
                .order_by(Media.chat_id, Media.message_id)
            )
            result = await session.execute(stmt)
            return [
                {
                    "id": m.id,
                    "message_id": m.message_id,
                    "chat_id": m.chat_id,
                    "type": m.type,
                    "file_path": m.file_path,
                    "file_name": m.file_name,
                    "file_size": m.file_size,
                    "downloaded": m.downloaded,
                }
                for m in result.scalars()
            ]

    async def iter_media_paths_for_repair(self, batch_size: int = 500):
        """Yield ``(id, file_path, file_name)`` batches for the #175 repair pass.

        Keyset-paginated on the primary key and projecting only the three columns
        the repair needs, so memory stays bounded regardless of table size. The
        full-table materialization in ``get_media_for_verification`` OOM-killed
        the 256m backup container on large archives; this streams instead.
        """
        last_id: str | None = None
        while True:
            async with self.db_manager.async_session_factory() as session:
                stmt = (
                    select(Media.id, Media.file_path, Media.file_name)
                    .where(or_(Media.downloaded == 1, Media.file_path.isnot(None)))
                    .order_by(Media.id)
                    .limit(batch_size)
                )
                if last_id is not None:
                    stmt = stmt.where(Media.id > last_id)
                rows = (await session.execute(stmt)).all()
            if not rows:
                return
            yield [{"id": r[0], "file_path": r[1], "file_name": r[2]} for r in rows]
            last_id = rows[-1][0]
            if len(rows) < batch_size:
                return

    async def update_media_file_path(self, media_id: str, file_path: str) -> None:
        """Update the stored file_path for a single media record."""
        async with self.db_manager.async_session_factory() as session:
            stmt = update(Media).where(Media.id == media_id).values(file_path=file_path)
            await session.execute(stmt)
            await session.commit()

    async def mark_media_for_redownload(self, media_id: str) -> None:
        """Mark a media record as needing re-download."""
        async with self.db_manager.async_session_factory() as session:
            stmt = update(Media).where(Media.id == media_id).values(downloaded=0, file_path=None, download_date=None)
            await session.execute(stmt)
            await session.commit()

    # ========== Reaction Operations ==========

    @retry_on_locked()
    async def insert_reactions(self, message_id: int, chat_id: int, reactions: list[dict[str, Any]]) -> None:
        """Insert reactions for a message using upsert to avoid sequence issues."""
        if not reactions:
            return

        async with self.db_manager.async_session_factory() as session:
            # Delete existing reactions first
            await session.execute(
                delete(Reaction).where(and_(Reaction.message_id == message_id, Reaction.chat_id == chat_id))
            )
            await session.commit()

        # Insert in a separate transaction to avoid sequence conflicts
        async with self.db_manager.async_session_factory() as session:
            for reaction in reactions:
                try:
                    r = Reaction(
                        message_id=message_id,
                        chat_id=chat_id,
                        emoji=reaction["emoji"],
                        user_id=reaction.get("user_id"),
                        count=reaction.get("count", 1),
                    )
                    session.add(r)
                    await session.flush()  # Flush each to catch errors early
                except Exception as e:
                    if "duplicate key" in str(e).lower() or "unique" in str(e).lower():
                        # Sequence out of sync - reset and retry
                        logger.warning("Reactions sequence out of sync, resetting...")
                        await session.rollback()
                        await self._reset_reactions_sequence()
                        # Retry the insert
                        async with self.db_manager.async_session_factory() as retry_session:
                            r = Reaction(
                                message_id=message_id,
                                chat_id=chat_id,
                                emoji=reaction["emoji"],
                                user_id=reaction.get("user_id"),
                                count=reaction.get("count", 1),
                            )
                            retry_session.add(r)
                            await retry_session.commit()
                        return  # Exit after recovery
                    raise

            await session.commit()

    async def _reset_reactions_sequence(self) -> None:
        """Reset the reactions table sequence to max(id) + 1."""
        async with self.db_manager.async_session_factory() as session:
            if self.db_manager.db_type == "postgresql":
                await session.execute(
                    text("SELECT setval('reactions_id_seq', COALESCE((SELECT MAX(id) FROM reactions), 0) + 1, false)")
                )
                await session.commit()
                logger.info("Reset reactions_id_seq sequence")

    async def get_reactions(self, message_id: int, chat_id: int) -> list[dict[str, Any]]:
        """Get all reactions for a message."""
        async with self.db_manager.async_session_factory() as session:
            stmt = (
                select(Reaction)
                .where(and_(Reaction.message_id == message_id, Reaction.chat_id == chat_id))
                .order_by(Reaction.emoji)
            )
            result = await session.execute(stmt)
            return [{"emoji": r.emoji, "user_id": r.user_id, "count": r.count} for r in result.scalars()]

    async def get_media_messages(
        self,
        chat_id: int,
        media_type: str | None = None,
        limit: int = 50,
        before: int | None = None,
    ) -> dict[str, Any]:
        """Get messages that have media for a chat, with optional type filter.

        Args:
            chat_id: Chat ID
            media_type: Optional filter (photo, video, voice, document, animation)
            limit: Max results (caller clamps to 1..200)
            before: Message-ID cursor for pagination (return messages with id < before)

        Returns:
            Dict with "messages" list and "has_more" bool
        """
        async with self.db_manager.async_session_factory() as session:
            stmt = (
                select(
                    Message,
                    User.first_name,
                    User.last_name,
                    User.username,
                    Media.id.label("media_id"),
                    Media.type.label("media_type"),
                    Media.file_path.label("media_file_path"),
                    Media.skip_reason.label("media_skip_reason"),
                    Media.file_name.label("media_file_name"),
                    Media.file_size.label("media_file_size"),
                    Media.mime_type.label("media_mime_type"),
                    Media.width.label("media_width"),
                    Media.height.label("media_height"),
                    Media.duration.label("media_duration"),
                )
                .join(Media, and_(Media.message_id == Message.id, Media.chat_id == Message.chat_id))
                .outerjoin(User, Message.sender_id == User.id)
                .where(Message.chat_id == chat_id)
            )

            if media_type:
                stmt = stmt.where(Media.type == media_type)

            if before is not None:
                stmt = stmt.where(Message.id < before)

            # Fetch limit+1 to determine has_more
            stmt = stmt.order_by(Message.id.desc()).limit(limit + 1)

            result = await session.execute(stmt)
            rows = result.all()
            has_more = len(rows) > limit
            rows = rows[:limit]

            messages = []
            for row in rows:
                msg = self._message_to_dict(row.Message)
                msg["first_name"] = row.first_name
                msg["last_name"] = row.last_name
                msg["username"] = row.username
                msg["media"] = {
                    "id": row.media_id,
                    "type": row.media_type,
                    "file_path": row.media_file_path,
                    "skip_reason": row.media_skip_reason,
                    "file_name": row.media_file_name,
                    "file_size": row.media_file_size,
                    "mime_type": row.media_mime_type,
                    "width": row.media_width,
                    "height": row.media_height,
                    "duration": row.media_duration,
                }
                messages.append(msg)

            return {"messages": messages, "has_more": has_more}

    async def get_media_for_message(self, chat_id: int, message_id: int) -> dict[str, Any] | None:
        """Get the first media record for a specific message."""
        async with self.db_manager.async_session_factory() as session:
            stmt = select(Media).where(
                and_(Media.chat_id == chat_id, Media.message_id == message_id)
            ).limit(1)
            result = await session.execute(stmt)
            m = result.scalar_one_or_none()
            if not m:
                return None
            return {
                "id": m.id, "message_id": m.message_id, "chat_id": m.chat_id,
                "type": m.type, "file_path": m.file_path, "downloaded": m.downloaded,
            }

    # ========== Media Gallery (cursor-paginated, per-media-item) ==========

    async def get_media_paginated(
        self,
        chat_id: int,
        media_types: list[str] | None = None,
        limit: int = 50,
        before_id: str | None = None,
    ) -> dict[str, Any]:
        """Get paginated downloaded media records for a chat's media gallery.

        Unlike ``get_media_messages`` (which keys results by message), this returns
        one entry per media item, enabling album-aware galleries.

        Uses a composite cursor (Message.date, Media.id) for deterministic ordering
        so albums (multiple media sharing one message_id) paginate without overlap.

        Args:
            chat_id: Chat identifier
            media_types: Optional list of media types to include (e.g. ["photo", "video"])
            limit: Max items to return (caller clamps to 1..200)
            before_id: Media-ID cursor; return items strictly older than this item

        Returns:
            Dict with "items" (list of media dicts) and "has_more" (bool)
        """
        async with self.db_manager.async_session_factory() as session:
            stmt = (
                select(
                    Media,
                    Message.date,
                    Message.sender_name,
                    User.first_name,
                    User.last_name,
                    User.username,
                )
                .join(
                    Message,
                    and_(
                        Media.message_id == Message.id,
                        Media.chat_id == Message.chat_id,
                    ),
                )
                .outerjoin(User, Message.sender_id == User.id)
            )
            stmt = stmt.where(and_(Media.chat_id == chat_id, Media.downloaded == 1))

            if media_types:
                stmt = stmt.where(Media.type.in_(media_types))

            if before_id:
                cursor_stmt = (
                    select(Media.id, Message.date)
                    .join(
                        Message,
                        and_(Media.message_id == Message.id, Media.chat_id == Message.chat_id),
                    )
                    .where(Media.id == before_id)
                )
                cursor_result = await session.execute(cursor_stmt)
                cursor_row = cursor_result.one_or_none()
                if cursor_row is None:
                    return {"items": [], "has_more": False}
                cursor_media_id, cursor_date = cursor_row
                stmt = stmt.where(
                    or_(
                        Message.date < cursor_date,
                        and_(Message.date == cursor_date, Media.id < cursor_media_id),
                    )
                )

            stmt = stmt.order_by(Message.date.desc(), Media.id.desc())
            stmt = stmt.limit(limit + 1)
            result = await session.execute(stmt)
            rows = result.all()

            has_more = len(rows) > limit
            items = [
                {
                    "id": media.id,
                    "message_id": media.message_id,
                    "chat_id": media.chat_id,
                    "type": media.type,
                    "file_path": media.file_path,
                    "file_name": media.file_name,
                    "file_size": media.file_size,
                    "mime_type": media.mime_type,
                    "width": media.width,
                    "height": media.height,
                    "duration": media.duration,
                    "message_date": msg_date.isoformat() if msg_date else None,
                    "sender_name": (
                        sender_name or f"{first_name or ''} {last_name or ''}".strip() or username or None
                    ),
                }
                for media, msg_date, sender_name, first_name, last_name, username in rows[:limit]
            ]

            return {"items": items, "has_more": has_more}

    async def get_media_counts(self, chat_id: int) -> dict[str, int]:
        """Get count of downloaded media grouped by type for a chat.

        Args:
            chat_id: Chat identifier

        Returns:
            Dict mapping media type to count (only types with count > 0)
        """
        async with self.db_manager.async_session_factory() as session:
            stmt = (
                select(Media.type, func.count())
                .where(and_(Media.chat_id == chat_id, Media.downloaded == 1))
                .group_by(Media.type)
            )
            result = await session.execute(stmt)
            return {row[0]: row[1] for row in result.all()}
