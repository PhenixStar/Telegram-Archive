"""Media and reaction database operations mixin.

Handles insert, query, update, delete for media files and message reactions.
"""

import json
import logging
import re
from collections.abc import Collection, Iterable
from datetime import datetime
from typing import Any

from sqlalchemy import and_, delete, func, insert, or_, select, text, update

from ..message_utils import stored_media_file_id, utcnow_naive
from .adapter import _strip_tz, retry_on_locked
from .models import (
    CustomEmoji,
    Media,
    MediaVersion,
    Message,
    MessageVersion,
    Reaction,
    ReactionHistory,
    User,
)

logger = logging.getLogger(__name__)

# ``reconcile_replaced_media`` outcomes.
MEDIA_REPLACED = "replaced"
MEDIA_SUPERSEDED = "superseded"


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
        media. So the file decides, by the ids rows record
        (``telegram_file_id``); an id read from an old file name is a guess and
        never keeps a download out, or the row would wait for its file for good:

        - the row under the id records this file, or none: write;
        - the row records another file: nothing is written to it
          (``_keep_late_download``);
        - no row under the id, but the message's current media records another
          file: the same;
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
            await session.execute(select(Media.telegram_file_id).where(Media.id == media_data["id"]))
        ).first()
        if row is not None:
            if row.telegram_file_id is None or str(row.telegram_file_id) == file_id:
                return True
        else:
            if message is None:
                return True
            current = (
                await session.execute(
                    select(Media.telegram_file_id).where(
                        and_(Media.chat_id == chat_id, Media.message_id == message_id)
                    )
                )
            ).all()
            known = {str(r.telegram_file_id) for r in current if r.telegram_file_id is not None}
            if not known or file_id in known:
                return True
        logger.debug("Media changed while it was downloading; the current media is left as it is")
        await self._keep_late_download(session, media_data, message)
        return False

    async def _keep_late_download(self, session, media_data: dict[str, Any], message: Message | None) -> None:
        """Give a downloaded file to the earlier media of the message that is waiting for it.

        Only a ``media_versions`` row of this very file that has no file yet
        (kept by ``keep_replaced_media`` while its download was still running)
        takes it. No new version is ever added here: when the archive holds
        another file for the message and no earlier media of this file, the
        read may be newer than the archive (an edit that replaced the media was
        missed), and the file Telegram serves now must never be recorded as an
        earlier version. Such a file is refused and nothing is kept; a version
        that already has its file keeps it.
        """
        if message is None:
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
        if not versions:
            logger.debug("Media write refused: the archive holds another file for this message, nothing kept")
            return
        if media_data.get("downloaded") and not any(version.downloaded for version in versions):
            await self._fill_media_version_file(session, versions[0].id, media_data)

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

        ``reconcile_replaced_media`` without the superseded answer.
        """
        outcome = await self.reconcile_replaced_media(
            chat_id,
            message_id,
            media_type,
            telegram_file_id,
            source=source,
            edit_date=edit_date,
            edit_hide=edit_hide,
        )
        return outcome == MEDIA_REPLACED

    @retry_on_locked()
    async def reconcile_replaced_media(
        self,
        chat_id: int,
        message_id: int,
        media_type: str | None,
        telegram_file_id: str | None,
        *,
        source: str | None,
        edit_date: datetime | None,
        edit_hide: int | bool | None,
    ) -> str | None:
        """Keep the message's media as an earlier version when an edit replaced the file.

        Returns ``MEDIA_REPLACED`` when it did; ``MEDIA_SUPERSEDED`` when the
        current media row records another file (``telegram_file_id``, not a
        guess from a file name) and the read shows no edit that can have
        replaced it, so the caller must not download this read's file for the
        message (it would be written nowhere and must not become an earlier
        version); None otherwise.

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
            return None
        file_id = str(telegram_file_id)
        # Lock-free first look: a re-read of unchanged media pays no write lock.
        async with self.db_manager.async_session_factory() as session:
            if await self._replacement_candidate(session, chat_id, message_id, media_type, file_id) is None:
                return None

        async with self.db_manager.async_session_factory() as session:
            message = await self._load_message_for_update(session, chat_id, message_id)
            if message is None:
                return None
            row = await self._replacement_candidate(session, chat_id, message_id, media_type, file_id)
            if row is None:
                return None
            if not self._shows_replacing_edit(message, edit_date, edit_hide):
                logger.debug("Media replacement refused: the read shows no edit that replaced it")
                if row.telegram_file_id is not None and str(row.telegram_file_id) != file_id:
                    return MEDIA_SUPERSEDED
                return None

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
            return MEDIA_REPLACED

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
                    "content_hash": m.content_hash,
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

    async def mark_media_for_redownload(self, media_id: str, *, keep_path: bool = False) -> None:
        """Mark a media record as needing re-download.

        ``keep_path`` keeps ``file_path``: the row still names the link whose
        ``_shared`` file is gone, and the next download puts the bytes back
        under that link's own target, so the link and every other link to the
        same target resolve again. A row with a path stays in the media
        verification set, which is what fetches it again here.
        """
        values: dict[str, Any] = {"downloaded": 0, "download_date": None}
        if not keep_path:
            values["file_path"] = None
        async with self.db_manager.async_session_factory() as session:
            await session.execute(update(Media).where(Media.id == media_id).values(**values))
            await session.commit()

    async def get_media_paths_by_content_hash(self, content_hash: str, *, limit: int = 20) -> list[str]:
        """Stored paths of media rows with this content hash.

        The places a copy of the same bytes may already sit, for repairing a
        row whose own file is gone. Paths as stored.
        """
        if not content_hash:
            return []
        async with self.db_manager.async_session_factory() as session:
            stmt = (
                select(Media.file_path)
                .where(Media.content_hash == content_hash, Media.file_path.isnot(None))
                .distinct()
                .limit(limit)
            )
            return [value for (value,) in (await session.execute(stmt)).all()]

    async def count_shared_blob_references(self, blobs: Collection[tuple[str, str | None]]) -> dict[str, int]:
        """How many media and earlier-media rows still refer to each ``_shared`` blob, keyed by file name.

        ``blobs`` pairs a file name with its content hash (or None). A row of
        ``media`` or ``media_versions`` (the media an edit replaced keeps its
        file) refers to a blob when it names the same file (``file_name``) or
        holds the same bytes (``content_hash``). Both count because neither is
        complete alone: rows written before content hashing carry no hash, and
        a blob reused for a duplicate under another name is named by its hash
        only. A blob with any reference must stay. Unreferenced names are left out.
        """
        wanted = {name: content_hash for name, content_hash in blobs if name}
        counts: dict[str, int] = {}
        if not wanted:
            return counts
        async with self.db_manager.async_session_factory() as session:
            for name, content_hash in wanted.items():
                total = 0
                for model in (Media, MediaVersion):
                    match = model.file_name == name
                    if content_hash:
                        match = or_(match, model.content_hash == content_hash)
                    total += (
                        await session.execute(select(func.count()).select_from(model).where(match))
                    ).scalar_one()
                if total:
                    counts[name] = total
        return counts

    async def referenced_file_paths(self, values: Collection[str]) -> set[str]:
        """The subset of ``values`` that some ``media`` or ``media_versions`` row names as its ``file_path``."""
        wanted = [value for value in dict.fromkeys(values) if value]
        found: set[str] = set()
        if not wanted:
            return found
        async with self.db_manager.async_session_factory() as session:
            for start in range(0, len(wanted), 500):
                chunk = wanted[start : start + 500]
                for model in (Media, MediaVersion):
                    stmt = select(model.file_path).where(model.file_path.in_(chunk)).distinct()
                    found.update(value for (value,) in (await session.execute(stmt)).all())
        return found

    async def count_media_rows_in_folder(self, chat_id: int, folder_prefixes: Collection[str]) -> int:
        """Media rows whose files sit in a chat's media folder.

        A row belongs when it carries the chat id, or when its stored path
        starts with one of ``folder_prefixes`` (a legacy row of another id form
        can still point there).
        """
        prefixes = [prefix for prefix in folder_prefixes if prefix]
        match = or_(Media.chat_id == chat_id, *(Media.file_path.startswith(p, autoescape=True) for p in prefixes))
        async with self.db_manager.async_session_factory() as session:
            return (await session.execute(select(func.count()).select_from(Media).where(match))).scalar_one()

    async def iter_media_for_verification(self, batch_size: int = 500):
        """Yield batches of the media rows that should have files on disk.

        Same rows and fields as ``get_media_for_verification`` (plus
        ``content_hash``), keyset-paginated on the primary key so memory stays
        bounded on a large archive. Used by the ``check-media`` command.
        """
        last_id: str | None = None
        while True:
            async with self.db_manager.async_session_factory() as session:
                stmt = (
                    select(
                        Media.id,
                        Media.message_id,
                        Media.chat_id,
                        Media.type,
                        Media.file_path,
                        Media.file_name,
                        Media.file_size,
                        Media.downloaded,
                        Media.content_hash,
                    )
                    .where(or_(Media.downloaded == 1, Media.file_path.isnot(None)))
                    .order_by(Media.id)
                    .limit(batch_size)
                )
                if last_id is not None:
                    stmt = stmt.where(Media.id > last_id)
                rows = (await session.execute(stmt)).all()
            if not rows:
                return
            yield [
                {
                    "id": r[0],
                    "message_id": r[1],
                    "chat_id": r[2],
                    "type": r[3],
                    "file_path": r[4],
                    "file_name": r[5],
                    "file_size": r[6],
                    "downloaded": r[7],
                    "content_hash": r[8],
                }
                for r in rows
            ]
            last_id = rows[-1][0]
            if len(rows) < batch_size:
                return

    # ========== Reaction Operations ==========

    async def insert_reactions(self, message_id: int, chat_id: int, reactions: list[dict[str, Any]]) -> None:
        """Store a message's full reaction snapshot (kept for callers of the old API).

        Delegates to ``reconcile_reactions``: an emoji the snapshot no longer
        holds is stamped as taken back rather than deleted. An empty list is
        ignored, as it always was; a caller that knows the snapshot is full and
        empty calls ``reconcile_reactions`` itself.
        """
        if not reactions:
            return
        await self.reconcile_reactions(message_id, chat_id, reactions, mark_removed=True)

    async def _reset_reactions_sequence(self) -> None:
        """Reset the reactions table sequence to max(id) + 1."""
        async with self.db_manager.async_session_factory() as session:
            if self.db_manager.db_type == "postgresql":
                for table in ("reactions", "reaction_history"):
                    await session.execute(
                        text(
                            f"SELECT setval('{table}_id_seq', COALESCE((SELECT MAX(id) FROM {table}), 0) + 1, false)"
                        )
                    )
                await session.commit()
                logger.info("Reset reactions_id_seq and reaction_history_id_seq sequences")

    async def get_reactions(self, message_id: int, chat_id: int) -> list[dict[str, Any]]:
        """Get the live reactions of a message.

        Rows of a reaction that was taken back (``removed_at`` set) are kept
        in the archive but are not part of the live count; ``get_removed_reactions``
        lists them.
        """
        async with self.db_manager.async_session_factory() as session:
            stmt = (
                select(Reaction)
                .where(
                    and_(
                        Reaction.message_id == message_id,
                        Reaction.chat_id == chat_id,
                        Reaction.removed_at.is_(None),
                    )
                )
                .order_by(Reaction.emoji)
            )
            result = await session.execute(stmt)
            return [{"emoji": r.emoji, "user_id": r.user_id, "count": r.count} for r in result.scalars()]

    @retry_on_locked()
    async def get_message_ids_with_reaction_rows(self, chat_id: int, message_ids: list[int]) -> set[int]:
        """The subset of ``message_ids`` holding any reaction row (live or taken back) in this chat.

        One indexed probe per commit batch lets the sweep skip reconciling an
        empty snapshot for a message with no rows, the overwhelming majority,
        where the reconcile could only be a no-op.
        """
        found: set[int] = set()
        if not message_ids:
            return found
        async with self.db_manager.async_session_factory() as session:
            # 500-id chunks keep the IN list under every backend's bind-parameter ceiling.
            for start in range(0, len(message_ids), 500):
                result = await session.execute(
                    select(Reaction.message_id)
                    .where(Reaction.chat_id == chat_id, Reaction.message_id.in_(message_ids[start : start + 500]))
                    .distinct()
                )
                found.update(result.scalars().all())
        return found

    @retry_on_locked()
    async def reconcile_reactions(
        self,
        message_id: int,
        chat_id: int,
        rows: list[dict[str, Any]],
        *,
        mark_removed: bool = True,
        source: str | None = None,
        _after_seq_reset: bool = False,
    ) -> str:
        """Make a message's stored reactions match a FULL snapshot, keeping what went.

        ``rows`` is the complete current state as reaction rows
        (``[{"emoji", "user_id", "count"}]``, the shape ``insert_reactions``
        takes): one row per known reactor plus a ``user_id`` None row for the
        rest. An emoji's total is the sum of its rows. Never pass a partial
        snapshot: an emoji missing from ``rows`` is taken as gone.

        - An emoji whose rows already match is left alone, so ``created_at``
          (first seen) survives re-scans. One that changed gets its rows
          rewritten, keeping the earliest ``created_at``.
        - An emoji absent from ``rows`` is stamped ``removed_at`` (default) or,
          with ``mark_removed`` False, deleted. This runs for an empty ``rows`` too.
        - ``reaction_history`` gets a row for every emoji whose total differs
          from the newest row kept for it (0 when it went), tagged ``source``.
          An emoji with stored rows and no history first gets the baseline
          those rows stand for, the same one migration 026 seeds.
        - A message that is not archived is left alone.

        Returns ``"reconciled"`` | ``"noop"`` | ``"no_message"``.
        """
        desired = _desired_reaction_rows(rows)
        async with self.db_manager.async_session_factory() as session:
            message_stmt = select(Message.id).where(Message.id == message_id, Message.chat_id == chat_id)
            if not self._is_sqlite:
                # Serialises two writers of one message's reactions on PostgreSQL;
                # SQLite already allows one writer at a time.
                message_stmt = message_stmt.with_for_update()
            if (await session.execute(message_stmt)).first() is None:
                return "no_message"

            existing = (
                (
                    await session.execute(
                        select(Reaction).where(Reaction.message_id == message_id, Reaction.chat_id == chat_id)
                    )
                )
                .scalars()
                .all()
            )
            by_emoji: dict[str, list[Reaction]] = {}
            for row in existing:
                by_emoji.setdefault(row.emoji, []).append(row)
            # What each emoji's rows held before this reconcile, for a baseline.
            before = {
                emoji: [(r.count, r.created_at, r.removed_at) for r in emoji_rows]
                for emoji, emoji_rows in by_emoji.items()
            }
            newest_kept = await _newest_reaction_history(session, chat_id, message_id)

            now = utcnow_naive()
            changed = False
            replaced: list[Reaction] = []
            for emoji, wanted in desired.items():
                emoji_rows = by_emoji.get(emoji, [])
                current = {(r.user_id, r.count) for r in emoji_rows if r.removed_at is None}
                if current == set(wanted.items()) and all(r.removed_at is None for r in emoji_rows):
                    continue
                first_seen = min((r.created_at for r in emoji_rows if r.created_at), default=now)
                for row in emoji_rows:
                    await session.delete(row)
                for user_id, count in wanted.items():
                    replaced.append(
                        Reaction(
                            message_id=message_id,
                            chat_id=chat_id,
                            emoji=emoji,
                            user_id=user_id,
                            count=count,
                            created_at=first_seen,
                            removed_at=None,
                        )
                    )
                changed = True

            for emoji, emoji_rows in by_emoji.items():
                if emoji in desired:
                    continue
                for row in emoji_rows:
                    if not mark_removed:
                        await session.delete(row)
                        changed = True
                    elif row.removed_at is None:
                        row.removed_at = now
                        changed = True

            history_written = False
            for emoji in sorted(set(by_emoji) | set(desired)):
                new_count = sum(desired.get(emoji, {}).values())
                kept = newest_kept.get(emoji)
                if kept is None and emoji in before:
                    for state in _reaction_baseline(before[emoji], chat_id, message_id, emoji, now):
                        session.add(state)
                        kept = state.count
                    history_written = True
                if kept != new_count:
                    session.add(
                        ReactionHistory(
                            chat_id=chat_id,
                            message_id=message_id,
                            emoji=emoji,
                            count=new_count,
                            previous_count=kept,
                            observed_at=now,
                            source=source,
                        )
                    )
                    history_written = True

            if not changed and not history_written:
                return "noop"

            # A custom emoji seen for the first time gets a pending row in the
            # same transaction; the backup fetches its file later.
            await self._note_custom_emoji(session, {i for e in desired if (i := custom_emoji_reaction_id(e))})

            try:
                # Deletes first: a rewritten emoji reuses (emoji, user_id) pairs
                # that uq_reaction holds until the old rows are gone.
                await session.flush()
                session.add_all(replaced)
                await session.commit()
            except Exception as e:
                await session.rollback()
                # A stale PostgreSQL serial (the long-standing reactions_id_seq
                # drift) collides with a new row: reset it and apply the same
                # snapshot once more, so it is not dropped until the next scan.
                text_lower = str(e).lower()
                if not _after_seq_reset and ("duplicate key" in text_lower or "unique" in text_lower):
                    logger.warning("Reaction write collided, resetting sequences and retrying once")
                    await self._reset_reactions_sequence()
                    return await self.reconcile_reactions(
                        message_id, chat_id, rows, mark_removed=mark_removed, source=source, _after_seq_reset=True
                    )
                raise
            return "reconciled" if changed else "noop"

    async def get_removed_reactions(self, chat_id: int, message_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
        """The reactions taken back of each message, for the viewer, newest first.

        One entry per emoji, from its latest drop in ``reaction_history``: a
        state whose count is below the one before it. ``count`` is how many
        went, ``count_before`` the count before the drop (a partial drop reads
        "2 of 7"), ``removed_at`` when the archive saw it, and ``back_at``
        when an emoji taken back completely was seen again. An emoji with no
        history falls back to its stamped rows: listed while it is not live,
        with the count it had when it went. Never a reactor id.
        """
        result: dict[int, list[dict[str, Any]]] = {}
        if not message_ids:
            return result
        history = await self.get_reaction_history(chat_id, message_ids)
        tombstones: dict[int, dict[str, dict[str, Any]]] = {}
        live: dict[int, set[str]] = {}
        async with self.db_manager.async_session_factory() as session:
            for start in range(0, len(message_ids), 500):
                chunk = message_ids[start : start + 500]
                stmt = select(Reaction.message_id, Reaction.emoji, Reaction.count, Reaction.removed_at).where(
                    Reaction.chat_id == chat_id, Reaction.message_id.in_(chunk)
                )
                for message_id, emoji, count, removed_at in (await session.execute(stmt)).all():
                    if removed_at is None:
                        live.setdefault(message_id, set()).add(emoji)
                        continue
                    entry = tombstones.setdefault(message_id, {}).get(emoji)
                    if entry is None:
                        tombstones[message_id][emoji] = {"emoji": emoji, "count": count or 1, "removed_at": removed_at}
                    else:
                        entry["count"] += count or 1
                        entry["removed_at"] = max(entry["removed_at"], removed_at)
        for message_id in message_ids:
            entries = _removed_reactions(
                history.get(message_id, []), tombstones.get(message_id, {}), live.get(message_id, set())
            )
            if entries:
                result[message_id] = entries
        return result

    async def get_reaction_history(self, chat_id: int, message_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
        """Every kept reaction state of each message, oldest first (``emoji``, ``count``,
        ``previous_count``, ``observed_at``, ``source``). Messages with none are left out."""
        result: dict[int, list[dict[str, Any]]] = {}
        if not message_ids:
            return result
        async with self.db_manager.async_session_factory() as session:
            for start in range(0, len(message_ids), 500):
                stmt = (
                    select(ReactionHistory)
                    .where(
                        ReactionHistory.chat_id == chat_id,
                        ReactionHistory.message_id.in_(message_ids[start : start + 500]),
                    )
                    .order_by(ReactionHistory.message_id, ReactionHistory.observed_at, ReactionHistory.id)
                )
                for row in (await session.execute(stmt)).scalars():
                    result.setdefault(row.message_id, []).append(
                        {
                            "emoji": row.emoji,
                            "count": row.count,
                            "previous_count": row.previous_count,
                            "observed_at": row.observed_at,
                            "source": row.source,
                        }
                    )
        return result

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

    # ========== Custom emoji ==========

    async def _note_custom_emoji(self, session, document_ids: Iterable[int]) -> None:
        """Add a pending ``custom_emoji`` row for each id not known yet, in the caller's transaction.

        ON CONFLICT DO NOTHING: a known id keeps its row as it is. The ids go
        sorted, so two writers meeting the same new ids take them in the same
        order and never wait on each other in a circle on PostgreSQL.
        """
        ids = sorted(set(document_ids))
        if not ids:
            return
        if self._is_sqlite:
            from sqlalchemy.dialects.sqlite import insert as dialect_insert
        else:
            from sqlalchemy.dialects.postgresql import insert as dialect_insert
        now = utcnow_naive()
        for start in range(0, len(ids), _CHUNK):
            stmt = dialect_insert(CustomEmoji).values(
                [{"document_id": document_id, "first_seen": now} for document_id in ids[start : start + _CHUNK]]
            )
            await session.execute(stmt.on_conflict_do_nothing(index_elements=["document_id"]))

    @retry_on_locked()
    async def note_custom_emoji(self, document_ids: Iterable[int]) -> int:
        """Add a pending row for each id not known yet; how many were new. No query for no ids."""
        ids = sorted({i for i in document_ids if custom_emoji_document_id(i) is not None})
        if not ids:
            return 0
        async with self.db_manager.async_session_factory() as session:
            known: set[int] = set()
            for start in range(0, len(ids), _CHUNK):
                result = await session.execute(
                    select(CustomEmoji.document_id).where(CustomEmoji.document_id.in_(ids[start : start + _CHUNK]))
                )
                known.update(result.scalars().all())
            fresh = [document_id for document_id in ids if document_id not in known]
            if not fresh:
                return 0
            await self._note_custom_emoji(session, fresh)
            await session.commit()
            return len(fresh)

    @staticmethod
    def _pending_custom_emoji(max_attempts: int):
        return and_(
            CustomEmoji.downloaded == 0,
            CustomEmoji.skip_reason.is_(None),
            CustomEmoji.attempts < max_attempts,
        )

    async def get_pending_custom_emoji(self, limit: int, max_attempts: int) -> list[int]:
        """Ids still to fetch, oldest first: not downloaded, no skip reason, under ``max_attempts``."""
        async with self.db_manager.async_session_factory() as session:
            result = await session.execute(
                select(CustomEmoji.document_id)
                .where(self._pending_custom_emoji(max_attempts))
                .order_by(CustomEmoji.first_seen, CustomEmoji.document_id)
                .limit(limit)
            )
            return list(result.scalars().all())

    async def count_pending_custom_emoji(self, max_attempts: int) -> int:
        """How many ids ``get_pending_custom_emoji`` would list with no limit."""
        async with self.db_manager.async_session_factory() as session:
            result = await session.execute(
                select(func.count()).select_from(CustomEmoji).where(self._pending_custom_emoji(max_attempts))
            )
            return int(result.scalar() or 0)

    @retry_on_locked()
    async def update_custom_emoji(self, document_id: int, values: dict[str, Any]) -> None:
        """Write what a fetch learned about one id: its file, its kind, or why it holds none."""
        values = {key: value for key, value in values.items() if key in _CUSTOM_EMOJI_WRITABLE}
        if not values:
            return
        async with self.db_manager.async_session_factory() as session:
            await session.execute(update(CustomEmoji).where(CustomEmoji.document_id == document_id).values(**values))
            await session.commit()

    @retry_on_locked()
    async def count_custom_emoji_attempt(self, document_id: int, reason: str, max_attempts: int) -> bool:
        """One more fetch that found nothing; at ``max_attempts`` the row gets ``reason``.

        Two UPDATE statements, not a read and a write: the listener and a
        backup run can count the same id at once without losing an attempt.
        True when this attempt capped the row.
        """
        pending = and_(CustomEmoji.document_id == document_id, CustomEmoji.downloaded == 0)
        async with self.db_manager.async_session_factory() as session:
            counted = await session.execute(
                update(CustomEmoji).where(pending).values(attempts=func.coalesce(CustomEmoji.attempts, 0) + 1)
            )
            if not counted.rowcount:
                await session.rollback()
                return False
            capped = await session.execute(
                update(CustomEmoji)
                .where(pending, CustomEmoji.attempts >= max_attempts, CustomEmoji.skip_reason.is_(None))
                .values(skip_reason=reason)
            )
            await session.commit()
            return bool(capped.rowcount)

    async def get_custom_emoji(self, document_ids: Iterable[int]) -> dict[int, dict[str, Any]]:
        """{id: row} of the known ids among ``document_ids``; unknown ids are left out."""
        ids = sorted({i for i in document_ids if custom_emoji_document_id(i) is not None})
        rows: dict[int, dict[str, Any]] = {}
        if not ids:
            return rows
        async with self.db_manager.async_session_factory() as session:
            for start in range(0, len(ids), _CHUNK):
                result = await session.execute(
                    select(CustomEmoji).where(CustomEmoji.document_id.in_(ids[start : start + _CHUNK]))
                )
                for row in result.scalars().all():
                    rows[row.document_id] = {
                        "document_id": row.document_id,
                        "file_name": row.file_name,
                        "mime_type": row.mime_type,
                        "alt": row.alt,
                        "text_color": row.text_color,
                        "downloaded": row.downloaded,
                        "skip_reason": row.skip_reason,
                    }
        return rows

    async def get_message_custom_emoji(self, chat_id: int, message_ids: Collection[int]) -> dict[int, dict[int, int]]:
        """{message id: {entity offset: document id}} of the custom emoji in some messages' text.

        Read here because a document id is above 2**53: the browser cannot
        take it from the messages API's JSON numbers without losing digits, so
        the viewer asks for the exact ids by message and offset instead.
        Messages without one are left out.
        """
        ids = sorted({int(i) for i in message_ids})
        found: dict[int, dict[int, int]] = {}
        if not ids:
            return found
        async with self.db_manager.async_session_factory() as session:
            for start in range(0, len(ids), _CHUNK):
                result = await session.execute(
                    select(Message.id, Message.raw_data).where(
                        Message.chat_id == chat_id,
                        Message.id.in_(ids[start : start + _CHUNK]),
                        Message.raw_data.like(_CUSTOM_EMOJI_LIKE),
                    )
                )
                for message_id, raw_data in result.all():
                    offsets = custom_emoji_offsets(_raw_entities(raw_data))
                    if offsets:
                        found[message_id] = offsets
        return found

    async def get_stored_custom_emoji_ids(self) -> set[int]:
        """Every custom emoji id the archive already holds: reactions, their history, text and its versions.

        A full read of the four tables (``LIKE`` filtered, streamed), meant for
        the one collection after the upgrade, not for every run.
        """
        ids: set[int] = set()
        async with self.db_manager.async_session_factory() as session:
            for table in (Reaction, ReactionHistory):
                result = await session.execute(select(table.emoji).where(table.emoji.like("custom\\_%", escape="\\")).distinct())
                ids.update(i for e in result.scalars().all() if (i := custom_emoji_reaction_id(e)))
            for column, extract in ((Message.raw_data, _raw_entities), (MessageVersion.entities, _json_entities)):
                stream = await session.stream(
                    select(column).where(column.like(_CUSTOM_EMOJI_LIKE)).execution_options(yield_per=1000)
                )
                async for (value,) in stream:
                    ids.update(custom_emoji_ids_from_entities(extract(value)))
        return ids


# ========== Custom emoji helpers (module level, stdlib only: the viewer image has no telethon) ==========

_CHUNK = 500
_CUSTOM_EMOJI_LIKE = '%"custom_emoji"%'
_CUSTOM_EMOJI_WRITABLE = frozenset(
    {"file_name", "mime_type", "width", "height", "alt", "text_color", "downloaded", "skip_reason", "download_date"}
)
# The file of a custom emoji is kept once per id under <media>/<CUSTOM_EMOJI_DIR>.
CUSTOM_EMOJI_DIR = "_emoji"
CUSTOM_EMOJI_REACTION_RE = re.compile(r"^custom_(\d{1,19})$")
CUSTOM_EMOJI_FILE_RE = re.compile(r"^\d{1,19}\.(webp|tgs|webm)$")
# The three kinds Telegram serves a custom emoji as, the same as stickers.
CUSTOM_EMOJI_EXTENSIONS = {"image/webp": ".webp", "application/x-tgsticker": ".tgs", "video/webm": ".webm"}
_MAX_DOCUMENT_ID = 2**63 - 1


def custom_emoji_document_id(value: object) -> int | None:
    """A positive 64-bit document id, or None."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 < value <= _MAX_DOCUMENT_ID else None


def custom_emoji_reaction_id(emoji: object) -> int | None:
    """The document id of a stored ``custom_<id>`` reaction, or None for any other value."""
    match = CUSTOM_EMOJI_REACTION_RE.match(emoji) if isinstance(emoji, str) else None
    return custom_emoji_document_id(int(match[1])) if match else None


def custom_emoji_offsets(entities: object) -> dict[int, int]:
    """{offset: document id} of the ``custom_emoji`` entities in a stored entity list."""
    found: dict[int, int] = {}
    for entity in entities if isinstance(entities, list) else ():
        if isinstance(entity, dict) and entity.get("type") == "custom_emoji":
            document_id = custom_emoji_document_id(entity.get("document_id"))
            offset = entity.get("offset")
            if document_id is not None and isinstance(offset, int) and not isinstance(offset, bool):
                found[offset] = document_id
    return found


def custom_emoji_ids_from_entities(entities: object) -> set[int]:
    """The custom emoji ids of a stored entity list (anything else yields nothing)."""
    return set(custom_emoji_offsets(entities).values())


def custom_emoji_file_name(document_id: int, mime_type: object) -> str | None:
    """``<id>.webp|.tgs|.webm`` for a kind the viewer draws, else None."""
    extension = CUSTOM_EMOJI_EXTENSIONS.get(mime_type.lower() if isinstance(mime_type, str) else "")
    return f"{document_id}{extension}" if extension and custom_emoji_document_id(document_id) is not None else None


def _json_entities(value: object) -> object:
    """A JSON entity list (``message_versions.entities``) parsed; None when unreadable."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _raw_entities(raw_data: object) -> object:
    """The ``entities`` of a ``raw_data`` blob (JSON text or dict); None when it has none."""
    parsed = _json_entities(raw_data)
    return parsed.get("entities") if isinstance(parsed, dict) else None


# ========== Reaction helpers (module level: no adapter state) ==========


def _desired_reaction_rows(rows: list[dict[str, Any]]) -> dict[str, dict[int | None, int]]:
    """A snapshot's rows as {emoji: {user_id: count}}, positive counts only.

    Duplicate (emoji, user_id) pairs are summed, so uq_reaction can never
    collide on a snapshot that names one reactor twice.
    """
    desired: dict[str, dict[int | None, int]] = {}
    for row in rows:
        emoji = row.get("emoji")
        if not emoji:
            continue
        try:
            count = int(row.get("count", 1) or 0)
        except (TypeError, ValueError):
            continue
        if count <= 0:
            continue
        per_user = desired.setdefault(emoji, {})
        user_id = row.get("user_id")
        per_user[user_id] = per_user.get(user_id, 0) + count
    return desired


async def _newest_reaction_history(session, chat_id: int, message_id: int) -> dict[str, int]:
    """The count of the newest ``reaction_history`` row per emoji of one message."""
    ranked = (
        select(
            ReactionHistory.emoji,
            ReactionHistory.count,
            func.row_number()
            .over(
                partition_by=ReactionHistory.emoji,
                order_by=(ReactionHistory.observed_at.desc(), ReactionHistory.id.desc()),
            )
            .label("rank"),
        )
        .where(ReactionHistory.chat_id == chat_id, ReactionHistory.message_id == message_id)
        .subquery()
    )
    result = await session.execute(select(ranked.c.emoji, ranked.c.count).where(ranked.c.rank == 1))
    return {row.emoji: row.count for row in result}


def _reaction_baseline(
    rows: list[tuple[int | None, datetime | None, datetime | None]],
    chat_id: int,
    message_id: int,
    emoji: str,
    now: datetime,
) -> list[ReactionHistory]:
    """The history an emoji's stored rows stand for, before it had any.

    ``rows`` are (count, created_at, removed_at) as stored before the
    reconcile. One state with the last total they held: the live rows' sum
    when any is live, else every row's (the count it had when it went), a
    stamped row without a positive count read as one. It is dated when the
    archive first saw the emoji. An emoji taken back gets a second state,
    count 0, dated by its latest stamp. Migration 026 seeds exactly this in SQL.
    """
    live = [count or 0 for count, _created, removed in rows if removed is None]
    if live:
        total = sum(live)
    else:
        total = sum(count if count and count > 0 else 1 for count, _created, _removed in rows)
    total = total if total > 0 else 1
    first_seen = min((created or removed or now) for _count, created, removed in rows)
    key = {"chat_id": chat_id, "message_id": message_id, "emoji": emoji}
    baseline = [ReactionHistory(**key, count=total, previous_count=None, observed_at=first_seen, source="baseline")]
    if not live:
        baseline.append(
            ReactionHistory(
                **key,
                count=0,
                previous_count=total,
                observed_at=max(removed for _count, _created, removed in rows if removed is not None),
                source="baseline",
            )
        )
    return baseline


def _removed_reactions(
    history: list[dict[str, Any]], tombstones: dict[str, dict[str, Any]], live: set[str]
) -> list[dict[str, Any]]:
    """The reactions taken back of one message, newest first, one entry per emoji.

    See ``MediaMixin.get_removed_reactions`` for the fields.
    """
    by_emoji: dict[str, list[dict[str, Any]]] = {}
    for state in history:
        by_emoji.setdefault(state["emoji"], []).append(state)
    entries: list[dict[str, Any]] = []
    for emoji, states in by_emoji.items():
        drop_index = None
        for index, state in enumerate(states):
            previous = state["previous_count"]
            if previous is not None and state["count"] < previous:
                drop_index = index
        if drop_index is None:
            continue
        drop = states[drop_index]
        back_at = None
        if drop["count"] == 0:
            back_at = next((later["observed_at"] for later in states[drop_index + 1 :] if later["count"] > 0), None)
        entries.append(
            {
                "emoji": emoji,
                "count": drop["previous_count"] - drop["count"],
                "count_before": drop["previous_count"],
                "removed_at": drop["observed_at"],
                "back_at": back_at,
            }
        )
    for emoji, removed in tombstones.items():
        if emoji in by_emoji or emoji in live:
            continue
        entries.append({**removed, "count_before": removed["count"], "back_at": None})
    return sorted(entries, key=lambda removed: (removed["removed_at"], removed["emoji"]), reverse=True)
