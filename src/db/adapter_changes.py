"""Tag search, the what-changed feed, and the change-aware export reads.

Discovery features ported from upstream (semantic ports, not cherry-picks —
upstream carries a multi-account ChatScope/ref layer this archive does not
have), sharing one module:

- ``TagSearchMixin.search_messages_by_tag`` serves the #hashtag/$cashtag
  click-through: tap a tag in a rendered message to see every other message
  using it.
- ``ChangeFeedMixin.get_recent_changes`` serves the what-changed feed: the
  deletions, edits, replaced media and reactions taken back the archive kept,
  read from ``messages.is_deleted``/``deleted_at``, ``message_versions``,
  ``media_versions`` and ``reaction_history``, paged by a lossless cursor.
- ``ExportHistoryMixin`` (``ChangeFeedMixin``'s base, so the adapter picks it
  up without another mixin in its list) holds the export building blocks:
  a chat or window's messages with their media and every kept version, and
  the ``changed_since`` selection that catches changes to old messages.

This archive holds one Telegram account per database, so there is no
account_id/ChatScope/chat-ref indirection to ride the way upstream's does.
Every query takes ``allowed_chat_ids`` straight from the caller
(``get_user_chat_ids``) and filters with a plain ``chat_id IN (...)`` in SQL —
that set IS the whole entitlement surface here, so a restricted viewer's
query can never touch a chat outside it.
"""

import base64
import binascii
import json
import re
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, or_, select, text, tuple_, union_all
from sqlalchemy.orm import aliased

from .models import (
    Chat,
    Media,
    MediaVersion,
    Message,
    MessageSnapshot,
    MessageVersion,
    ReactionHistory,
    User,
)


class TagSearchMixin:
    """Messages carrying a given #hashtag or $CASHTAG, newest first."""

    async def search_messages_by_tag(
        self,
        tag: str,
        *,
        allowed_chat_ids: set[int] | None,
        chat_id: int | None = None,
        outgoing_only: bool = False,
        limit: int = 50,
        offset: int = 0,
        scan_cap: int = 3000,
    ) -> dict[str, Any]:
        """Messages carrying ``tag`` as a whole token, newest first.

        The tag view's data source: SQL prefilters with an escaped ILIKE
        (works identically on SQLite and PostgreSQL, same pattern
        ``get_messages_paginated`` already uses for its text search) and a
        word-boundary regex post-filter drops substring hits ('#tag' inside
        '#taglonger'). ``chat_id`` narrows to one chat (the This Chat tab);
        ``outgoing_only`` is My Messages (the archive owner's side of every
        conversation). ``allowed_chat_ids`` is the caller's entitlement
        (``get_user_chat_ids``); when it is a set, every query below adds
        ``Message.chat_id.in_(allowed_chat_ids)`` so a restricted viewer's tag
        search can only ever touch entitled chats.

        Offset paging re-scans from the top by design — tag result sets are
        small, and each request bounds its own scan (``scan_cap`` prefilter
        rows) via a keyset cursor walked in bounded chunks, so no single call
        can walk the whole messages table. When the cap truncates the scan,
        ``has_more`` stays False — pages past the cap are unreachable through
        an offset API, and advertising them would loop the client forever —
        and ``truncated`` turns True so the UI can say the search was cut
        short.

        Returns ``{"results": [...], "has_more": bool, "truncated": bool,
        "total": int | None, "total_capped": bool | None}``. ``total`` is the
        number of matches inside the scan cap, counted on the first page
        (``offset=0``) only, with the same predicate and the same chat
        restriction as the rows; ``total_capped`` says the scan stopped at the
        cap before the table ended, so the real number may be larger. Later
        pages answer None for both, so paging costs what it did before;
        rows carry message id/date/text/is_outgoing/sender_name plus
        chat_id/chat_title/chat_type so the viewer can jump straight to the
        message.
        """
        # Hashtags search case-insensitively (official Telegram behavior);
        # cashtags are uppercase-only entities, so '$TSLA' must not match
        # '$tsla' in text (that is not the same entity).
        flags = re.IGNORECASE if tag.startswith("#") else 0
        boundary = re.compile(rf"(?<![\w#$]){re.escape(tag)}(?!\w)", flags)
        escaped = tag.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
        # The first page collects every match inside the scan cap: the viewer
        # reads the total there, once per query. Later pages (offset paging
        # re-scans from the top) stop at the row that proves has_more.
        counting = offset == 0
        needed = scan_cap if counting else offset + limit + 1
        matched: list[dict[str, Any]] = []
        scanned = 0
        cursor: tuple[Any, ...] | None = None
        chunk = max(limit * 3, 60)
        exhausted = False

        async with self.db_manager.async_session_factory() as session:
            while len(matched) < needed and scanned < scan_cap:
                stmt = (
                    select(
                        Message.id,
                        Message.date,
                        Message.text,
                        Message.reply_to_top_id,
                        Message.is_outgoing,
                        Message.sender_name,
                        Message.chat_id,
                        Chat.title,
                        Chat.first_name,
                        Chat.last_name,
                        Chat.username,
                        Chat.type.label("chat_type"),
                    )
                    .join(Chat, Chat.id == Message.chat_id)
                    .where(Message.text.isnot(None))
                    .where(Message.text.ilike(f"%{escaped}%", escape="\\"))
                )
                if chat_id is not None:
                    stmt = stmt.where(Message.chat_id == chat_id)
                if outgoing_only:
                    stmt = stmt.where(Message.is_outgoing == 1)
                if allowed_chat_ids is not None:
                    stmt = stmt.where(Message.chat_id.in_(allowed_chat_ids))
                order_cols = (Message.date, Message.chat_id, Message.id)
                if cursor is not None:
                    stmt = stmt.where(tuple_(*order_cols) < cursor)
                # Never read past the cap: a whole last chunk would let the total
                # depend on the page size the client asked for.
                take = min(chunk, scan_cap - scanned)
                stmt = stmt.order_by(*(col.desc() for col in order_cols)).limit(take)

                rows = (await session.execute(stmt)).mappings().all()
                scanned += len(rows)
                for row in rows:
                    if not boundary.search(row["text"] or ""):
                        continue
                    title = (
                        row["title"]
                        or " ".join(part for part in (row["first_name"], row["last_name"]) if part)
                        or row["username"]
                        or "Unknown"
                    )
                    matched.append(
                        {
                            "id": row["id"],
                            "date": row["date"].isoformat() if hasattr(row["date"], "isoformat") else row["date"],
                            "text": row["text"],
                            "reply_to_top_id": row["reply_to_top_id"],
                            "is_outgoing": bool(row["is_outgoing"]),
                            "sender_name": row["sender_name"],
                            "chat_id": row["chat_id"],
                            "chat_title": title,
                            "chat_type": row["chat_type"],
                        }
                    )
                    if len(matched) >= needed:
                        break
                # A chunk shorter than asked for is the end of the table. On the
                # first page `needed` is the cap and `take` never reads past it.
                if len(rows) < take:
                    exhausted = True
                    break
                cursor = tuple(rows[-1][key] for key in ("date", "chat_id", "id"))

        truncated = not exhausted and scanned >= scan_cap and len(matched) <= offset + limit
        return {
            "results": matched[offset : offset + limit],
            "has_more": len(matched) > offset + limit,
            "truncated": truncated,
            # Only the first page counts; later pages answer None.
            "total": len(matched) if counting else None,
            "total_capped": (not exhausted) if counting else None,
        }


# ---------------------------------------------------------------------------
# What changed: one total order and the cursor that names a place in it
# ---------------------------------------------------------------------------

# The feed pages through one total order: the row's date, newest first; at one
# date the kinds in this order; then each kind's own row keys, highest first.
# A cursor names one row's place in that order, so the next page starts right
# after it and a row sharing its date is never skipped.
CHANGE_KIND_ORDER = ("deleted", "edited", "media_replaced", "reaction")
# How many integer keys each kind's rows carry in the cursor: a deletion is
# the message itself (chat_id, id); the others are their history row's id.
CHANGE_KIND_KEY_COUNT = {"deleted": 2, "edited": 1, "media_replaced": 1, "reaction": 1}
_CURSOR_MAX_LENGTH = 512


def encode_changes_cursor(date: datetime, kind: str, keys: Sequence[int]) -> str:
    """The opaque ``cursor`` of one What changed row.

    Plain url-safe base64 of ``[date, kind, keys]``. Not sealed, unlike
    upstream's: this viewer already sends every row's ``chat_id`` to the
    browser, and a cursor grants nothing, since entitlements are applied in
    SQL on every page. An edited cursor can only move where a walk resumes.
    """
    payload = json.dumps([date.isoformat(timespec="microseconds"), kind, [int(k) for k in keys]])
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def decode_changes_cursor(cursor: str) -> tuple[datetime, str, tuple[int, ...]]:
    """(date as naive UTC, kind, keys) from a ``cursor``. ValueError when it is not one."""
    if not isinstance(cursor, str) or not cursor or len(cursor) > _CURSOR_MAX_LENGTH:
        raise ValueError("not a changes cursor")
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        date_text, kind, keys = json.loads(raw)
        if not isinstance(date_text, str):
            raise ValueError("date is not text")
        date = datetime.fromisoformat(date_text)
    except (ValueError, TypeError, binascii.Error) as e:
        raise ValueError("not a changes cursor") from e
    if not isinstance(kind, str) or kind not in CHANGE_KIND_KEY_COUNT:
        raise ValueError("not a changes cursor")
    if not isinstance(keys, list) or len(keys) != CHANGE_KIND_KEY_COUNT[kind]:
        raise ValueError("not a changes cursor")
    # Every key is a 64-bit integer column; a larger one would overflow in the driver.
    if not all(isinstance(k, int) and not isinstance(k, bool) and -(2**63) <= k < 2**63 for k in keys):
        raise ValueError("not a changes cursor")
    if date.tzinfo:
        date = date.astimezone(UTC).replace(tzinfo=None)
    return date, kind, tuple(keys)


def _changes_after_cursor(kind: str, date_col, key_cols: Sequence, cursor: tuple[datetime, str, tuple[int, ...]]):
    """The rows of ``kind`` that come after ``cursor`` in the feed's order."""
    cursor_date, cursor_kind, cursor_keys = cursor
    rank = CHANGE_KIND_ORDER.index(kind)
    cursor_rank = CHANGE_KIND_ORDER.index(cursor_kind)
    if rank < cursor_rank:
        # This kind's rows at the cursor's date came before it.
        return date_col < cursor_date
    if rank > cursor_rank:
        # This kind's rows at the cursor's date come after it.
        return date_col <= cursor_date
    # Same kind: at the cursor's date, the keys below the cursor's, compared
    # column by column (written out, so both dialects read it the same way).
    keys_below = or_(
        *(
            and_(*(key_cols[j] == cursor_keys[j] for j in range(i)), key_cols[i] < cursor_keys[i])
            for i in range(len(key_cols))
        )
    )
    # The leading ``date <= cursor`` is redundant, but it is a plain range bound
    # an index on the date can seek on; PostgreSQL does not take one out of an OR.
    return and_(date_col <= cursor_date, or_(date_col < cursor_date, and_(date_col == cursor_date, keys_below)))


def parse_utc_timestamp(value: str) -> datetime:
    """Parse an ISO 8601 timestamp to naive UTC, the form the archive stores.

    Takes a ``T`` or a space before the time, ``Z`` or an offset, or neither,
    in which case the time is already UTC. A bare date is its midnight. An
    offset converts the instant to UTC; it is never dropped. Raises
    ValueError for anything else, an empty value included.
    """
    text_value = value.strip() if isinstance(value, str) else ""
    if not text_value:
        raise ValueError("empty timestamp")
    parsed = datetime.fromisoformat(text_value.replace("Z", "+00:00").replace("z", "+00:00"))
    if parsed.tzinfo is not None:
        try:
            parsed = parsed.astimezone(UTC).replace(tzinfo=None)
        except OverflowError:
            raise ValueError(f"timestamp out of range: {value!r}") from None
    return parsed


# ---------------------------------------------------------------------------
# Export building blocks: messages of a chat or window, with media and history
# ---------------------------------------------------------------------------

# Messages read per round trip by the exports. Each batch's media and history
# are read with one IN per table, so a chat of any length is never held in
# memory at once and never costs one query per message.
EXPORT_BATCH_SIZE = 500


class ExportHistoryMixin:
    """Reads both chat exports share: every message with its media and kept history.

    Building blocks, so the viewer export (JSON and CSV), ``telegram-archive
    export`` and any later export format list the same rows the same way:

    * ``_changed_since_condition`` — messages whose archive record changed at
      or after a time (``export --changed-since`` / ``changed_since``).
    * ``_export_media_dict`` — one media as an export lists it.
    * ``_read_export_history`` — for a batch of messages, their current media
      and every earlier version, each version with the earlier media an edit
      replaced (paired by date, as the edit history pairs them).
    * ``iter_export_batches`` — a chat or window's messages, in batches, each
      message joined to its sender and carrying ``media`` and ``versions``.
    """

    async def _read_one_snapshot(self, session) -> None:
        """Make every read ``session`` runs from here on see the same archive state.

        An export reads messages, versions and media in separate statements.
        Under PostgreSQL's default READ COMMITTED each statement takes its own
        snapshot, so an edit landing between them would export the old text
        beside a version holding that same text; REPEATABLE READ gives the
        transaction one snapshot. SQLite's driver begins a transaction only
        before a write, so an explicit deferred BEGIN does the same there (the
        archive runs SQLite in WAL mode, so a reader never blocks the backup).
        Call it before the session runs anything.
        """
        if self.db_manager._is_sqlite:
            await session.execute(text("BEGIN"))
        else:
            await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})

    def _changed_since_condition(self, since: datetime):
        """Messages whose archive record changed at or after ``since`` (naive UTC).

        A message counts as changed when the archive first stored it
        (``created_at``), saw it deleted (``deleted_at``), or added a row to
        its history: a text version (``message_versions.captured_at``), an
        earlier media (``media_versions.captured_at``), a poll or preview
        state (``message_snapshots.observed_at``) or a reaction state
        (``reaction_history.observed_at``). Each is a range scan on that
        timestamp's own index (migration 027), so the cost follows how much
        changed, not how big the archive is.

        PostgreSQL gets one IN over their UNION ALL. SQLite cannot drive a
        lookup from a compound IN, so it gets one IN per select joined by OR,
        each of which it answers by primary key. Every select reads an alias,
        so it never correlates to an outer ``messages``.

        ``since`` must be a datetime: SQLite stores these columns as text with
        a space before the time, so a string bound with a ``T`` would compare
        wrongly and miss rows.
        """
        if not isinstance(since, datetime):
            raise TypeError("changed_since must be a datetime")

        def keys_of(model, id_column: str, column: str):
            row = aliased(model)
            return select(row.chat_id, getattr(row, id_column)).where(getattr(row, column) >= since)

        changed = (
            keys_of(Message, "id", "created_at"),
            keys_of(Message, "id", "deleted_at"),
            keys_of(MessageVersion, "message_id", "captured_at"),
            keys_of(MediaVersion, "message_id", "captured_at"),
            keys_of(MessageSnapshot, "message_id", "observed_at"),
            keys_of(ReactionHistory, "message_id", "observed_at"),
        )
        key = tuple_(Message.chat_id, Message.id)
        if self.db_manager._is_sqlite:
            return or_(*(key.in_(keys) for keys in changed))
        return key.in_(union_all(*changed))

    @staticmethod
    def _export_media_dict(row, *, media_id: str, with_file: bool = False) -> dict[str, Any]:
        """One media as the exports list it: what a reader needs to tell it apart.

        ``media_id`` is the media row's id, or for earlier media the id the row
        had when an edit replaced it (``media_versions.media_id``). No file
        path unless ``with_file``: that is for an export that copies the file
        itself (it adds the stored ``file_path`` and ``downloaded``).
        """
        media = {
            "media_id": media_id,
            "type": row.type,
            "file_name": row.file_name,
            "file_size": row.file_size,
            "mime_type": row.mime_type,
            "width": row.width,
            "height": row.height,
            "duration": row.duration,
        }
        if with_file:
            media["file_path"] = row.file_path
            media["downloaded"] = bool(row.downloaded)
        return media

    async def _read_export_history(
        self,
        session,
        keys: Sequence[tuple[int, int]],
        *,
        with_file: bool = False,
    ) -> dict[tuple[int, int], dict[str, list[dict[str, Any]]]]:
        """``{(chat_id, message_id): {"media": [...], "versions": [...]}}`` for a batch.

        ``media`` is the message's current media, oldest row first (the first
        is the one the viewer shows). ``versions`` is every earlier version the
        archive kept, oldest first, whatever its date: ``text``, ``date``,
        ``captured_at``, ``source``, ``entities``, ``rich_message`` and
        ``media``, the earlier media it was shown with. Earlier media sits
        under the text version with the same ``date``, the way the edit
        history pairs them; earlier media with no text version of its date is
        its own entry with ``text`` None and ``media_only`` True, so no kept
        file goes unlisted. Every key of ``keys`` is in the result.
        """
        history: dict[tuple[int, int], dict[str, list[dict[str, Any]]]] = {
            key: {"media": [], "versions": []} for key in keys
        }
        by_chat: dict[int, list[int]] = {}
        for chat_id, message_id in keys:
            by_chat.setdefault(chat_id, []).append(message_id)

        for chat_id, message_ids in by_chat.items():
            media_rows = (
                await session.execute(
                    select(Media)
                    .where(Media.chat_id == chat_id, Media.message_id.in_(message_ids))
                    .order_by(Media.message_id, Media.created_at, Media.id)
                )
            ).scalars()
            for row in media_rows:
                history[(chat_id, row.message_id)]["media"].append(
                    self._export_media_dict(row, media_id=row.id, with_file=with_file)
                )

            version_rows = (
                await session.execute(
                    select(MessageVersion)
                    .where(MessageVersion.chat_id == chat_id, MessageVersion.message_id.in_(message_ids))
                    .order_by(MessageVersion.message_id, MessageVersion.date, MessageVersion.id)
                )
            ).scalars()
            by_date: dict[tuple[int, datetime], dict[str, Any]] = {}
            for row in version_rows:
                version = self._message_version_detail_to_dict(row)
                version.pop("chat_id", None)
                version.pop("message_id", None)
                version["media"] = []
                history[(chat_id, row.message_id)]["versions"].append(version)
                by_date.setdefault((row.message_id, row.date), version)

            earlier_media = (
                await session.execute(
                    select(MediaVersion)
                    .where(MediaVersion.chat_id == chat_id, MediaVersion.message_id.in_(message_ids))
                    .order_by(MediaVersion.message_id, MediaVersion.id)
                )
            ).scalars()
            media_only_added = set()
            for row in earlier_media:
                media = self._export_media_dict(row, media_id=row.media_id, with_file=with_file)
                version = by_date.get((row.message_id, row.date))
                if version is None:
                    version = {
                        "text": None,
                        "date": row.date,
                        "captured_at": row.captured_at,
                        "source": row.source,
                        "entities": None,
                        "rich_message": None,
                        "media": [],
                        "media_only": True,
                    }
                    by_date[(row.message_id, row.date)] = version
                    history[(chat_id, row.message_id)]["versions"].append(version)
                    media_only_added.add(row.message_id)
                version["media"].append(media)
            # A media-only entry was appended after the text versions; put each
            # touched message's list back in date order (stable: ties keep the
            # text version first).
            for message_id in media_only_added:
                history[(chat_id, message_id)]["versions"].sort(key=lambda v: v["date"])
        return history

    @staticmethod
    def _export_conditions(
        chat_id: int | None,
        date_from: datetime | None,
        date_to: datetime | None,
        changed_since_condition=None,
    ) -> list:
        """The message filters both exports share. Both date bounds are inclusive."""
        conditions = []
        if chat_id is not None:
            conditions.append(Message.chat_id == chat_id)
        if date_from is not None:
            conditions.append(Message.date >= date_from)
        if date_to is not None:
            conditions.append(Message.date <= date_to)
        if changed_since_condition is not None:
            conditions.append(changed_since_condition)
        return conditions

    async def iter_export_batches(
        self,
        chat_id: int | None = None,
        *,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        changed_since: datetime | None = None,
        with_file: bool = False,
        batch_size: int = EXPORT_BATCH_SIZE,
    ) -> AsyncIterator[list[dict[str, Any]]]:
        """A chat's (or the archive's) messages for an export, in batches, oldest first.

        Each item is a list of up to ``batch_size`` entries, ordered by
        (date, chat_id, id): ``{"message": Message, "sender": {first_name,
        last_name, username}, "media": [...], "versions": [...]}`` with
        ``media``/``versions`` as ``_read_export_history`` builds them.
        Deleted messages are included (``Message.is_deleted``/``deleted_at``).
        ``date_from``/``date_to`` are inclusive bounds on the message's date;
        ``changed_since`` (naive UTC) keeps only messages whose archive record
        changed at or after it, each still with its whole history.

        Everything is read in one snapshot (``_read_one_snapshot``) and paged
        by keyset, never through an open cursor, so the batch's media and
        version reads can run between pages on either dialect.
        """
        batch_size = max(1, int(batch_size))
        changed = self._changed_since_condition(changed_since) if changed_since is not None else None
        conditions = self._export_conditions(chat_id, date_from, date_to, changed)
        order_cols = (Message.date, Message.chat_id, Message.id)
        async with self.db_manager.async_session_factory() as session:
            await self._read_one_snapshot(session)
            after: tuple[Any, ...] | None = None
            while True:
                stmt = (
                    select(Message, User.first_name, User.last_name, User.username)
                    .outerjoin(User, Message.sender_id == User.id)
                    .where(*conditions)
                )
                if after is not None:
                    stmt = stmt.where(tuple_(*order_cols) > after)
                stmt = stmt.order_by(*order_cols).limit(batch_size)
                rows = (await session.execute(stmt)).all()
                if not rows:
                    return
                history = await self._read_export_history(
                    session, [(row.Message.chat_id, row.Message.id) for row in rows], with_file=with_file
                )
                yield [
                    {
                        "message": row.Message,
                        "sender": {
                            "first_name": row.first_name,
                            "last_name": row.last_name,
                            "username": row.username,
                        },
                        **history[(row.Message.chat_id, row.Message.id)],
                    }
                    for row in rows
                ]
                if len(rows) < batch_size:
                    return
                last = rows[-1].Message
                after = (last.date, last.chat_id, last.id)

    async def iter_messages_for_export_with_history(
        self,
        chat_id: int,
        *,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        changed_since: datetime | None = None,
        with_file: bool = False,
        batch_size: int = EXPORT_BATCH_SIZE,
    ):
        """The viewer export's messages, one dict at a time (async generator).

        The shape ``get_messages_for_export`` has always streamed (``id``,
        ``date``, ``sender`` {name, username}, ``text``, ``is_outgoing``,
        ``reply_to``), plus what the archive kept: ``is_deleted``,
        ``deleted_at``, ``edit_date``, ``media`` and ``versions``. Dates are
        ISO 8601 strings, naive UTC.
        """

        def iso(value):
            return value.isoformat() if hasattr(value, "isoformat") else value

        async for batch in self.iter_export_batches(
            chat_id,
            date_from=date_from,
            date_to=date_to,
            changed_since=changed_since,
            with_file=with_file,
            batch_size=batch_size,
        ):
            for entry in batch:
                message = entry["message"]
                sender = entry["sender"]
                versions = [
                    {**version, "date": iso(version["date"]), "captured_at": iso(version["captured_at"])}
                    for version in entry["versions"]
                ]
                yield {
                    "id": message.id,
                    "date": iso(message.date),
                    "sender": {
                        "name": message.sender_name
                        or f"{sender['first_name'] or ''} {sender['last_name'] or ''}".strip()
                        or sender["username"]
                        or "Unknown",
                        "username": sender["username"],
                    },
                    "text": message.text,
                    "is_outgoing": bool(message.is_outgoing),
                    "reply_to": message.reply_to_msg_id,
                    "is_deleted": bool(message.is_deleted),
                    "deleted_at": iso(message.deleted_at),
                    "edit_date": iso(message.edit_date),
                    "media": entry["media"],
                    "versions": versions,
                }

    async def get_messages_for_backup_export(
        self,
        chat_id: int | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        *,
        changed_since: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """What ``telegram-archive export`` writes: ``(messages, message_versions)``.

        ``messages`` are ``_message_to_dict`` rows, oldest first, each with
        ``media`` and ``versions`` (``_read_export_history``); dates stay
        datetimes so they are written in the same format as the message's own.
        ``message_versions`` is the older flat list, kept for readers of it:
        windowed by the version's own date, read in the same snapshot. With
        ``changed_since`` it holds only versions of the exported messages.
        """
        messages: list[dict[str, Any]] = []
        async for batch in self.iter_export_batches(
            chat_id, date_from=start_date, date_to=end_date, changed_since=changed_since
        ):
            for entry in batch:
                message = self._message_to_dict(entry["message"])
                message["media"] = entry["media"]
                message["versions"] = entry["versions"]
                messages.append(message)

        async with self.db_manager.async_session_factory() as session:
            result = await session.execute(self._message_versions_query(chat_id, start_date, end_date))
            flat = [self._message_version_to_dict(row) for row in result.scalars()]
        if changed_since is not None:
            exported = {(m["chat_id"], m["id"]) for m in messages}
            flat = [v for v in flat if (v["chat_id"], v["message_id"]) in exported]
        return messages, flat


class ChangeFeedMixin(ExportHistoryMixin):
    """The what-changed feed (and, through its base, the change-aware export reads)."""

    async def get_recent_changes(
        self,
        *,
        since: datetime | None = None,
        before: datetime | None = None,
        cursor: str | tuple[datetime, str, tuple[int, ...]] | None = None,
        limit: int = 50,
        allowed_chat_ids: set[int] | None = None,
        chat_id: int | None = None,
        with_reactions: bool = False,
    ) -> list[dict[str, Any]]:
        """The what-changed feed: what the archive kept as messages changed.

        The archive's differentiator is that it KEEPS what disappeared; this
        is the query that lists it. Four streams share one shape:

        * ``deleted`` — soft-deleted messages (``is_deleted=1``), dated by
          ``deleted_at``, carrying the text the archive kept.
        * ``edited`` — ``message_versions`` rows, dated by ``captured_at``
          (when the archive observed the supersession), carrying the old text
          plus the message's CURRENT text.
        * ``media_replaced`` — ``media_versions`` rows: an edit replaced the
          message's photo or file, dated by ``captured_at``, carrying the
          earlier media's type and file name and the message's current text.
        * ``reaction`` — a reaction taken back: a ``reaction_history`` row
          whose count is below the one before it, dated by ``observed_at``,
          with the emoji, how many went (``count``), ``count_before`` and
          ``count_after``. Only with ``with_reactions``: reactions come and go
          far more often than the rest.

        Newest first, in one total order: the date, then the kind
        (``CHANGE_KIND_ORDER``), then the row's own keys. Every row carries a
        ``cursor`` naming its place; pass the last row's back as ``cursor``
        and the next page starts right after it, so a walk lists every row
        once even when many share one date. Each stream is read with that
        condition and the limit, then merged and cut to the limit, which is
        exact. ``before`` is the older, date-only bound kept for clients that
        still send it: exclusive, so it skips rows sharing the date it names.

        ``allowed_chat_ids`` (``get_user_chat_ids``) filters every stream in
        SQL like every other chat-scoped query; ``chat_id`` narrows to one
        chat and never widens (the caller checks it against the entitlement
        first). Hard deletions cannot appear: their content no longer exists
        (DELETION_MODE=soft is what feeds this).
        """
        per_stream = max(1, min(int(limit), 200))
        after = decode_changes_cursor(cursor) if isinstance(cursor, str) else cursor

        def _chat_fields(row) -> dict[str, Any]:
            name = row.title or " ".join(p for p in (row.first_name, row.last_name) if p) or row.username or ""
            return {"chat_id": row.chat_id, "title": name, "type": row.chat_type}

        chat_columns = (Chat.title, Chat.first_name, Chat.last_name, Chat.username, Chat.type.label("chat_type"))
        streams = {
            "deleted": (
                select(
                    Message.id.label("message_id"),
                    Message.chat_id,
                    Message.deleted_at.label("date"),
                    Message.chat_id.label("k0"),
                    Message.id.label("k1"),
                    Message.text,
                    Message.sender_name,
                    *chat_columns,
                )
                .join(Chat, Chat.id == Message.chat_id)
                .where(Message.is_deleted == 1, Message.deleted_at.isnot(None)),
                Message.chat_id,
                Message.deleted_at,
                (Message.chat_id, Message.id),
            ),
            "edited": (
                select(
                    MessageVersion.message_id,
                    MessageVersion.chat_id,
                    MessageVersion.captured_at.label("date"),
                    MessageVersion.id.label("k0"),
                    MessageVersion.text.label("old_text"),
                    Message.text.label("new_text"),
                    Message.sender_name,
                    *chat_columns,
                )
                .join(
                    Message,
                    and_(Message.chat_id == MessageVersion.chat_id, Message.id == MessageVersion.message_id),
                )
                .join(Chat, Chat.id == MessageVersion.chat_id)
                # A row needs a date to have a place in the cursor's order; the
                # column has a server default, so only a hand-written row lacks one.
                .where(MessageVersion.captured_at.isnot(None)),
                MessageVersion.chat_id,
                MessageVersion.captured_at,
                (MessageVersion.id,),
            ),
            "media_replaced": (
                select(
                    MediaVersion.message_id,
                    MediaVersion.chat_id,
                    MediaVersion.captured_at.label("date"),
                    MediaVersion.id.label("k0"),
                    MediaVersion.type.label("media_type"),
                    MediaVersion.file_name,
                    Message.text,
                    Message.sender_name,
                    *chat_columns,
                )
                .join(
                    Message,
                    and_(Message.chat_id == MediaVersion.chat_id, Message.id == MediaVersion.message_id),
                )
                .join(Chat, Chat.id == MediaVersion.chat_id),
                MediaVersion.chat_id,
                MediaVersion.captured_at,
                (MediaVersion.id,),
            ),
        }
        if with_reactions:
            streams["reaction"] = (
                select(
                    ReactionHistory.message_id,
                    ReactionHistory.chat_id,
                    ReactionHistory.observed_at.label("date"),
                    ReactionHistory.id.label("k0"),
                    ReactionHistory.emoji,
                    ReactionHistory.count,
                    ReactionHistory.previous_count,
                    Message.text,
                    Message.sender_name,
                    *chat_columns,
                )
                .join(
                    Message,
                    and_(Message.chat_id == ReactionHistory.chat_id, Message.id == ReactionHistory.message_id),
                )
                .join(Chat, Chat.id == ReactionHistory.chat_id)
                # The partial index's own predicate, so the feed reads only drops.
                .where(ReactionHistory.count < ReactionHistory.previous_count),
                ReactionHistory.chat_id,
                ReactionHistory.observed_at,
                (ReactionHistory.id,),
            )

        changes: list[dict[str, Any]] = []
        async with self.db_manager.async_session_factory() as session:
            for kind, (stmt, chat_col, date_col, key_cols) in streams.items():
                if since is not None:
                    stmt = stmt.where(date_col >= since)
                if before is not None:
                    stmt = stmt.where(date_col < before)
                if after is not None:
                    stmt = stmt.where(_changes_after_cursor(kind, date_col, key_cols, after))
                if allowed_chat_ids is not None:
                    stmt = stmt.where(chat_col.in_(allowed_chat_ids))
                if chat_id is not None:
                    stmt = stmt.where(chat_col == chat_id)
                stmt = stmt.order_by(date_col.desc(), *(col.desc() for col in key_cols)).limit(per_stream)
                for row in (await session.execute(stmt)).all():
                    changes.append(self._change_row(kind, row, _chat_fields(row)))

        # The streams' own order, merged: date, then kind, then keys.
        changes.sort(key=lambda c: c.pop("_order"), reverse=True)
        return changes[:per_stream]

    @staticmethod
    def _change_row(kind: str, row, chat: dict[str, Any]) -> dict[str, Any]:
        """One feed row of ``kind`` in the shape the API returns."""
        keys = tuple(getattr(row, f"k{i}") for i in range(CHANGE_KIND_KEY_COUNT[kind]))
        change: dict[str, Any] = {
            "kind": kind,
            "date": row.date.isoformat() if row.date else None,
            "cursor": encode_changes_cursor(row.date, kind, keys),
            "_order": (row.date, -CHANGE_KIND_ORDER.index(kind), keys),
            "chat": chat,
            "message_id": row.message_id,
            "sender_name": row.sender_name,
        }
        if kind == "deleted":
            change["text"] = row.text
        elif kind == "edited":
            change["old_text"] = row.old_text
            change["new_text"] = row.new_text
        elif kind == "media_replaced":
            change["media_type"] = row.media_type
            change["file_name"] = row.file_name
            change["text"] = row.text
        else:
            previous = row.previous_count or 0
            change["emoji"] = row.emoji
            change["count"] = previous - row.count
            change["count_before"] = previous
            change["count_after"] = row.count
            change["text"] = row.text
        return change
