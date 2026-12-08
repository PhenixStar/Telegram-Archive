"""Message-related database operations mixin.

Handles insert, query, update, delete for messages and related helpers.
"""

import hashlib
import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import and_, delete, exists, func, insert, literal, or_, select, union_all, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from ..message_utils import normalize_media_path, utcnow_naive
from .adapter import _strip_tz, retry_on_locked
from .models import (
    Media,
    MediaVersion,
    Message,
    MessageSnapshot,
    MessageVersion,
    Reaction,
    ReactionHistory,
    SyncStatus,
    User,
)


def _is_nonblank_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


# Message columns an upsert may refresh only when the writer supplied the key.
# _message_values materialises every column with a .get() default, so an absent
# key is indistinguishable from an explicit NULL by the time the upsert runs, and
# writing that NULL erases what an earlier writer captured (an import merge, for
# instance, carries no reply_to_top_id and would un-thread every forum message it
# overlaps). id, chat_id and date are required and always written.
_MESSAGE_OPTIONAL_UPDATE_KEYS = (
    "sender_id",
    "sender_name",
    "text",
    "reply_to_msg_id",
    "reply_to_top_id",
    "reply_to_text",
    "forward_from_id",
    "edit_date",
    "edit_hide",
    "raw_data",
    "is_outgoing",
    "is_pinned",
    "is_deleted",
    "deleted_at",
)


def _has_raw_payload(value: Any) -> bool:
    """True when a serialised raw_data blob carries anything worth keeping.

    An empty formatting list alone (``{"entities": []}``, a read of a message
    with no formatting and no other extras) is no payload either: it must not
    replace extras another writer archived, just as ``"{}"`` does not.
    """
    if not value or value == "{}":
        return False
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return True
    else:
        parsed = value
    if not isinstance(parsed, dict):
        return True
    return any(key != "entities" or entities != [] for key, entities in parsed.items())


# The formatting a read carries in raw_data. A read whose Rich Text Editor tree
# arrived cut short must not overwrite the archived formatting with the partial
# tree's.
_FORMATTING_KEYS = ("entities", "rich_message", "raw_text")


def _raw_data_dict(value: Any) -> dict:
    """A raw_data blob (JSON string or dict) as a dict."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _without_text_cut_short(row: Message, message_data: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
    """``values`` with ``row``'s text, edit date and formatting, when the read's text is that text cut short.

    A Rich Text Editor tree Telegram delivered cut short (``part=True``) and
    that could not be completed renders a prefix of the message's text; the
    writer says so with ``text_may_be_truncated``. When the archived text
    starts with it, the read keeps the archived text, edit date and
    formatting, and records no version. Any other text, and a read without the
    flag, go through the upsert rules as usual.
    """
    if not message_data.get("text_may_be_truncated"):
        return values
    if not (row.text or "").startswith(values.get("text") or ""):
        return values
    archived_raw = getattr(row, "raw_data", None)
    archived = _raw_data_dict(archived_raw)
    incoming = _raw_data_dict(values.get("raw_data"))
    if incoming:
        raw = dict(incoming)
        for key in _FORMATTING_KEYS:
            if key in archived:
                raw[key] = archived[key]
            else:
                raw.pop(key, None)
        raw_data = json.dumps(raw) if raw else "{}"
    else:
        # A read with no extras is no evidence: the archived blob stays as it is.
        raw_data = archived_raw if isinstance(archived_raw, str) and archived_raw else "{}"
    return {
        **values,
        "text": row.text,
        "edit_date": row.edit_date,
        "raw_data": raw_data,
    }


def _message_conflict_update_values(message_data: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
    """Build update values for message upserts without undoing soft deletes.

    Drops every column the caller did not supply, so a partial writer refreshes
    what it observed and leaves the rest of the archived row alone.
    """
    update_values = dict(values)
    for key in _MESSAGE_OPTIONAL_UPDATE_KEYS:
        if key not in message_data:
            update_values.pop(key, None)

    if not message_data.get("is_deleted"):
        update_values.pop("is_deleted", None)
        update_values.pop("deleted_at", None)
    elif "deleted_at" not in message_data:
        update_values.pop("deleted_at", None)
    if "is_pinned" not in message_data:
        update_values.pop("is_pinned", None)

    return update_values


def _datetime_hash_value(dt: datetime | None) -> str | None:
    dt = _strip_tz(dt)
    if dt is None:
        return None
    return dt.isoformat(timespec="microseconds")


def _message_version_hash(
    chat_id: int,
    message_id: int,
    text: str | None,
    date: datetime,
) -> str:
    # FROZEN CONTRACT: this exact encoding (key set, sort_keys, separators,
    # microsecond timespec) IS the dedup identity for message_versions rows via
    # the unique change_hash column. Changing any detail silently re-admits
    # duplicates of already-stored versions. Known accepted limit: repeated
    # no-edit_date edits that oscillate back to the same text reuse the same
    # fallback date and dedup into one row.
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "date": _datetime_hash_value(date),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _formatted_message_version_hash(
    chat_id: int,
    message_id: int,
    text: str | None,
    date: datetime,
    entities: list | None,
) -> str:
    """The dedup identity of a version whose frozen hash is already taken by other formatting.

    Two edits in one second that change only the formatting leave versions
    with the same text and the same date, so ``_message_version_hash`` gives
    both one identity. Only then is the version written under this hash, which
    adds its entities. Rows written under the frozen hash keep it, so its
    meaning for every stored row stays the same.
    """
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "date": _datetime_hash_value(date),
        "entities": entities or None,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _parsed_raw_data(raw_data: Any) -> dict | None:
    """``raw_data`` as a dict; ``{}`` when empty, None when it does not parse to an object."""
    if isinstance(raw_data, dict):
        return raw_data
    if not raw_data:
        return {}
    try:
        parsed = json.loads(raw_data)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _json_or_none(value: str | None) -> Any:
    """A JSON column's value, or None when it is empty or unreadable."""
    if not value:
        return None
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def _formatting_of(raw_data: Any) -> list | None:
    """The formatting entities in ``raw_data``, or None when it has none."""
    raw = _parsed_raw_data(raw_data)
    entities = raw.get("entities") if raw else None
    return entities if isinstance(entities, list) and entities else None


def _rich_message_of(raw_data: Any) -> dict | None:
    """The Rich Text Editor block tree in ``raw_data``, or None when it has none."""
    raw = _parsed_raw_data(raw_data)
    rich = raw.get("rich_message") if raw else None
    return rich if isinstance(rich, dict) and rich else None


def _known_formatting_changes(archived_raw_data: Any, entities: list | None, rich_message: dict | None) -> bool:
    """Whether a read's entities or block tree differ from what the archive knows.

    Only a key the archived ``raw_data`` has is compared. An absent key is
    unknown, not "no formatting": messages archived before formatting was
    captured, or by a writer that left an unformatted message's key out, have
    none. A difference against an unknown key is no edit; the key is filled
    instead.
    """
    raw = _parsed_raw_data(archived_raw_data)
    if raw is None:
        return False
    entities_changed = "entities" in raw and (entities or None) != _formatting_of(raw)
    rich_changed = "rich_message" in raw and (rich_message or None) != _rich_message_of(raw)
    return entities_changed or rich_changed


def _version_date(date: datetime | None, edit_date: datetime | None, edit_hide: Any) -> datetime | None:
    """When a text became current: its visible edit, or the send time.

    An ``edit_date`` Telegram hides (``edit_hide``, a reaction) is not an edit
    of the text, so a text carrying one has been current since it was sent.
    """
    if edit_hide:
        return _strip_tz(date)
    return _strip_tz(edit_date) or _strip_tz(date)


def _keep_archived_formatting(archived_raw_data: Any, incoming_raw_data: str) -> str:
    """``incoming_raw_data`` with the archived formatting kept in place.

    For a write that is not an edit (an import that renders text its own way,
    an older read, an edit Telegram hides). The archived formatting keys win;
    a key the archive does not have is filled from the incoming payload, except
    an empty formatting list, which never fills one (the archived formatting
    stays unknown until a read brings some). ``raw_text`` goes with the
    entities it indexes: when the archive knows the entities, its raw text
    stays too.
    """
    archived = _parsed_raw_data(archived_raw_data) or {}
    incoming = _parsed_raw_data(incoming_raw_data)
    if incoming is None:
        return incoming_raw_data
    merged = dict(incoming)
    for key in _FORMATTING_KEYS:
        if key in archived:
            merged[key] = archived[key]
        elif key == "raw_text" and "entities" in archived:
            merged.pop(key, None)
        elif key == "entities" and merged.get(key) == []:
            merged.pop(key)
    if merged == incoming:
        return incoming_raw_data
    return json.dumps(merged) if merged else "{}"


def _with_formatting_of(archived_raw_data: Any, incoming_raw_data: Any) -> str:
    """The archived ``raw_data`` with its formatting keys taken from the incoming one.

    For an edit: the old formatting has gone into the version it supersedes,
    and the rest of the archived payload stays as it was. A key the incoming
    read lacks is dropped, so no stale formatting sits beside the new text.
    """
    archived = _parsed_raw_data(archived_raw_data)
    incoming = _parsed_raw_data(incoming_raw_data)
    if archived is None or incoming is None:
        return incoming_raw_data if isinstance(incoming_raw_data, str) else json.dumps(incoming or {})
    merged = dict(archived)
    for key in _FORMATTING_KEYS:
        if key in incoming:
            merged[key] = incoming[key]
        else:
            merged.pop(key, None)
    return json.dumps(merged) if merged else "{}"


# The writers whose upserts are reads of the message from Telegram, so a newer
# edit_date with other formatting is an edit. An import renders text and
# formatting its own way, so a difference there is not evidence of an edit.
_TELEGRAM_READ_SOURCES = ("backup", "listener", "sync")


# message_snapshots: each kind and the raw_data key its first capture lives
# under. raw_data keeps that first capture; a later state goes to a row.
SNAPSHOT_RAW_KEYS = {"poll": "poll", "preview": "webpage"}


def _canonical_json(value: Any) -> str:
    """One spelling of a JSON value, for comparing two states."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _merge_poll_state(kept: dict | None, incoming: dict) -> dict:
    """The poll a read shows, laid over the newest state the archive kept.

    A read never takes away what the archive knows. A field the read leaves
    out or sends as None keeps its kept value: a poll update may carry the
    results alone, and Telegram leaves the per-option counts out while the
    account has not voted. An option once marked ``correct`` stays marked: a
    quiz's answer does not change, and a ``min`` update omits it.
    """
    state = dict(kept or {})
    for key, value in incoming.items():
        if key != "results" and value is not None:
            state[key] = value
    incoming_results = incoming.get("results")
    if isinstance(incoming_results, dict):
        kept_results = state.get("results") if isinstance(state.get("results"), dict) else {}
        results = dict(kept_results)
        if incoming_results.get("total_voters") is not None:
            results["total_voters"] = incoming_results["total_voters"]
        options = incoming_results.get("results")
        if options:
            known_correct = {
                option.get("option")
                for option in kept_results.get("results") or ()
                if isinstance(option, dict) and option.get("correct")
            }
            results["results"] = [
                {**option, "correct": True}
                if isinstance(option, dict) and not option.get("correct") and option.get("option") in known_correct
                else option
                for option in options
            ]
        elif "results" not in results:
            results["results"] = options
        state["results"] = results
    return state


def _observed_snapshot_states(raw_data: Any) -> dict[str, dict]:
    """The poll and preview a read's ``raw_data`` carries, by snapshot kind."""
    raw = _parsed_raw_data(raw_data)
    if not raw:
        return {}
    return {kind: raw[key] for kind, key in SNAPSHOT_RAW_KEYS.items() if isinstance(raw.get(key), dict) and raw[key]}


def _snapshot_plan(
    archived_raw_data: Any, newest: dict[str, dict], observed: dict[str, dict]
) -> tuple[list[tuple[str, dict]], dict[str, dict]]:
    """What a read of a poll or a link preview writes: (rows to add, raw_data keys to fill).

    The state a read is compared with is the newest snapshot row of that kind,
    or the first capture in ``raw_data`` when there is none. A row is added
    only when the state differs. When the archive kept no state at all (a
    message stored before its preview resolved, or by a listener that did not
    capture polls), a full state fills the missing ``raw_data`` key as the
    first capture and adds no row. A key that holds something other than an
    object, or a ``raw_data`` that does not parse, is never filled over.
    """
    archived = _parsed_raw_data(archived_raw_data)
    fillable = archived is not None
    rows: list[tuple[str, dict]] = []
    fills: dict[str, dict] = {}
    for kind, incoming in observed.items():
        raw_key = SNAPSHOT_RAW_KEYS[kind]
        first = (archived or {}).get(raw_key)
        kept = newest.get(kind, first if isinstance(first, dict) else None)
        state = _merge_poll_state(kept, incoming) if kind == "poll" else incoming
        if kept is None:
            full = bool(state.get("answers")) if kind == "poll" else True
            if full and fillable and raw_key not in (archived or {}):
                fills[raw_key] = state
                continue
        elif _canonical_json(state) == _canonical_json(kept):
            continue
        rows.append((kind, state))
    return rows, fills


def _keep_archived_snapshot_keys(archived_raw_data: Any, incoming_raw_data: str) -> str:
    """``incoming_raw_data`` with the archived poll and preview in place.

    ``raw_data`` keeps the first capture of both: a read with another state
    adds a ``message_snapshots`` row instead (``_snapshot_plan``). A key the
    archive does not have is left out here; the snapshot step fills it when
    the archive kept no state of that kind.
    """
    archived = _parsed_raw_data(archived_raw_data)
    incoming = _parsed_raw_data(incoming_raw_data)
    if incoming is None:
        return incoming_raw_data
    merged = dict(incoming)
    for key in SNAPSHOT_RAW_KEYS.values():
        if archived is not None and key in archived:
            merged[key] = archived[key]
        else:
            merged.pop(key, None)
    if merged == incoming:
        return incoming_raw_data
    return json.dumps(merged) if merged else "{}"


def _with_snapshot_fills(raw_data: Any, fills: dict[str, dict]) -> str:
    """``raw_data`` with the missing first captures ``_snapshot_plan`` chose to fill."""
    merged = dict(_parsed_raw_data(raw_data) or {})
    merged.update(fills)
    return json.dumps(merged)


logger = logging.getLogger(__name__)

# The OCR and transcription workers park a sentinel in ocr_text so a row they can
# never process stops coming back in the pending queue. It is bookkeeping, not a
# result, so the viewer must not render it as one.
_OCR_FAILURE_SENTINELS = frozenset({"[ocr_failed]", "[transcription_failed]"})


def _visible_ocr_text(value: str | None) -> str | None:
    """Return ocr_text for display, hiding the workers' failure sentinels."""
    return None if value in _OCR_FAILURE_SENTINELS else value


class MessageMixin:
    """Mixin providing message CRUD and query operations.

    Assumes ``self.db_manager`` and ``self._is_sqlite`` are set by the host class.
    """

    def _message_values(self, message_data: dict[str, Any]) -> dict[str, Any]:
        sender_name = message_data.get("sender_name")
        sender_name = sender_name.strip() if _is_nonblank_text(sender_name) else None
        return {
            "id": message_data["id"],
            "chat_id": message_data["chat_id"],
            "sender_id": message_data.get("sender_id"),
            "sender_name": sender_name,
            "date": _strip_tz(message_data["date"]),
            "text": message_data.get("text"),
            "reply_to_msg_id": message_data.get("reply_to_msg_id"),
            "reply_to_top_id": message_data.get("reply_to_top_id"),
            "reply_to_text": message_data.get("reply_to_text"),
            "forward_from_id": message_data.get("forward_from_id"),
            "edit_date": _strip_tz(message_data.get("edit_date")),
            "edit_hide": message_data.get("edit_hide"),
            "raw_data": self._serialize_raw_data(message_data.get("raw_data", {})),
            "is_outgoing": message_data.get("is_outgoing", 0),
            "is_pinned": message_data.get("is_pinned", 0),
            "is_deleted": message_data.get("is_deleted", 0),
            "deleted_at": _strip_tz(message_data.get("deleted_at")),
        }

    def _insert_message_stmt(self, values: dict[str, Any]):
        if self._is_sqlite:
            return sqlite_insert(Message).values(**values).on_conflict_do_nothing(index_elements=["id", "chat_id"])
        return pg_insert(Message).values(**values).on_conflict_do_nothing(index_elements=["id", "chat_id"])

    def _insert_message_version_stmt(self, values: dict[str, Any]):
        if self._is_sqlite:
            return sqlite_insert(MessageVersion).values(**values).on_conflict_do_nothing(index_elements=["change_hash"])
        return pg_insert(MessageVersion).values(**values).on_conflict_do_nothing(index_elements=["change_hash"])

    async def _record_message_version(
        self,
        session,
        chat_id: int,
        message_id: int,
        text: str | None,
        date: datetime,
        entities: list | None = None,
        source: str | None = None,
        rich_message: dict | None = None,
    ) -> bool:
        """Best-effort capture of a superseded version into message_versions.

        A version is the text, its formatting (``entities``, the list that was
        in ``raw_data["entities"]``, and ``rich_message``, the block tree of a
        Rich Text Editor message) and the path that saw it (``source``:
        listener, sync, backup or import). The formatting is not part of the
        frozen dedup hash: a version is identified by its text and the time it
        became current, and a formatting-only edit still gets its own row
        because every visible edit moves the time. Two such edits in one second
        do not: when the frozen hash is taken by a row with other entities, the
        version is written under a hash that adds its entities
        (``_formatting_collision_hash``), so neither formatting is lost. Rows
        from before migration 022 (``source`` NULL) never collide that way, so
        every stored row keeps deduplicating exactly as before. Runs inside a
        SAVEPOINT so an unexpected failure here can never poison the
        transaction or abort the message upsert/batch it belongs to (the
        expected duplicate case is already silenced by ON CONFLICT DO NOTHING
        on change_hash).
        """
        date = _strip_tz(date)
        if date is None:
            return False

        change_hash = _message_version_hash(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            date=date,
        )
        values = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "date": date,
            "change_hash": change_hash,
            "captured_at": utcnow_naive(),
            "entities": json.dumps(entities) if entities else None,
            "source": source,
            "rich_message": json.dumps(rich_message) if rich_message else None,
        }
        try:
            async with session.begin_nested():
                result = await session.execute(self._insert_message_version_stmt(values))
                if not result.rowcount:
                    salted = await self._formatting_collision_hash(session, values, entities)
                    if salted is not None:
                        values["change_hash"] = salted
                        result = await session.execute(self._insert_message_version_stmt(values))
        except Exception as e:
            logger.warning("Could not record a message version (%s); message update continues", type(e).__name__)
            return False
        return bool(result.rowcount)

    @staticmethod
    async def _formatting_collision_hash(session, values: dict[str, Any], entities: list | None) -> str | None:
        """The hash to keep a version under when its frozen hash holds other formatting, else None.

        None when the stored row is this very version (same entities), and for
        a stored row from before migration 022 (``source`` NULL): it never kept
        its formatting, so a difference against it is not one.
        """
        stored = (
            await session.execute(
                select(MessageVersion.entities, MessageVersion.source).where(
                    MessageVersion.change_hash == values["change_hash"]
                )
            )
        ).first()
        if stored is None or stored.source is None:
            return None
        if (_json_or_none(stored.entities) or None) == (entities or None):
            return None
        return _formatted_message_version_hash(
            values["chat_id"], values["message_id"], values["text"], values["date"], entities
        )

    async def _record_superseded_version(self, session, message: Message, source: str | None) -> bool:
        """Keep ``message`` as it is now (text, formatting, date) as the version an edit supersedes."""
        return await self._record_message_version(
            session=session,
            chat_id=message.chat_id,
            message_id=message.id,
            text=message.text,
            date=self._message_version_date(message),
            entities=_formatting_of(message.raw_data),
            rich_message=_rich_message_of(message.raw_data),
            source=source,
        )

    def _message_version_date(self, message: Message) -> datetime:
        return _version_date(message.date, message.edit_date, getattr(message, "edit_hide", None))

    def _should_apply_upsert_text(self, existing: Message, values: dict[str, Any]) -> bool:
        """Decide whether a re-scanned/imported message may replace archived text.

        Truth table (upsert sources: backup re-scan, gap-fill, import):
        - same text            -> never bump edit_date: Telegram bumps edit_date
                                  server-side for reaction-only changes, so
                                  treating an unchanged-text re-scan as an edit
                                  produced a phantom "edited" marker. A same-text
                                  read that changed the formatting or replaced the
                                  media is an edit through
                                  ``_is_upsert_formatting_edit`` /
                                  ``_is_upsert_media_edit`` instead. Non-text
                                  metadata still refreshes via _pending_update_values.
        - empty -> non-empty   -> always fill (late hydration), even without an
                                  edit_date; caller preserves the existing edit_date.
        - differing text, no incoming edit_date -> refuse: an upsert source with no
                                  edit evidence must never clobber archived text.
        - differing text, incoming edit_date >= archived (or archived None) -> apply.
          ``>=`` (not ``>``) is deliberate: listener and backup can deliver the same
          edit with equal timestamps but the text seen later is the fresher fetch.
        """
        new_text = values.get("text")
        new_edit_date = _strip_tz(values.get("edit_date"))
        old_text = existing.text
        old_edit_date = _strip_tz(existing.edit_date)

        if old_text == new_text:
            return False
        if (old_text is None or old_text == "") and new_text not in (None, ""):
            return True
        if new_edit_date is None:
            return False
        if old_edit_date is None:
            return True
        if new_edit_date >= old_edit_date:
            return True
        return False

    def _should_apply_edit_text(
        self,
        existing: Message,
        new_text: str,
        edit_date: datetime | None,
        formatting_changed: bool = False,
        same_date_applies: bool = False,
    ) -> bool:
        """Decide whether a live edit event (listener/sync) may replace archived text.

        Differs from the upsert policy on the no-edit_date case: a live event with
        ``edit_date=None`` is applied only when the archived row was never edited —
        an already-edited row is never rolled over on date-less evidence (rare
        bot-API edits may hit this; conservative by design, covered by tests).

        The same text is no edit unless ``formatting_changed`` says the event's
        formatting (or media) differs from the archived one in an edit Telegram
        shows. Telegram bumps ``edit_date`` for reaction-only changes, so
        applying a same-text event would move the date with no version and
        surface a phantom "edited" marker. Such an edit applies with a newer
        ``edit_date``: every edit moves the date. ``same_date_applies`` lets it
        apply with the same ``edit_date`` too: the date has one-second
        resolution and a bot can edit twice within one second, so a live event
        with other entities at the same date is the newer edit.
        """
        old_edit_date = _strip_tz(existing.edit_date)
        edit_date = _strip_tz(edit_date)

        if existing.text == new_text:
            if not formatting_changed or edit_date is None:
                return False
            if old_edit_date is None or edit_date > old_edit_date:
                return True
            return same_date_applies and edit_date == old_edit_date
        if edit_date is None:
            return old_edit_date is None
        if old_edit_date is None:
            return True
        return edit_date >= old_edit_date

    async def _load_message_for_update(self, session, chat_id: int, message_id: int) -> Message | None:
        if self._is_sqlite:
            # SQLite has no row-level SELECT FOR UPDATE. A no-op write acquires the
            # transaction's write lock before we re-read and decide whether to update.
            await session.execute(
                update(Message).where(and_(Message.chat_id == chat_id, Message.id == message_id)).values(id=Message.id)
            )
            stmt = select(Message).where(and_(Message.chat_id == chat_id, Message.id == message_id))
        else:
            stmt = select(Message).where(and_(Message.chat_id == chat_id, Message.id == message_id)).with_for_update()

        result = await session.execute(stmt.execution_options(populate_existing=True))
        return result.scalar_one_or_none()

    async def _load_message_snapshot(self, session, chat_id: int, message_id: int) -> Message | None:
        """Plain lock-free read, used only for the fast-path no-change check."""
        stmt = select(Message).where(and_(Message.chat_id == chat_id, Message.id == message_id))
        result = await session.execute(stmt.execution_options(populate_existing=True))
        return result.scalar_one_or_none()

    @staticmethod
    def _fills_unknown_edit_hide(existing: Message, edit_date: datetime | None, edit_hide: int | None) -> bool:
        """True when ``edit_hide`` fills a flag the archive never knew.

        Rows archived before migration 021 have ``edit_date`` and a NULL flag,
        and NULL reads as shown, so a reaction Telegram hid still shows a
        pencil. A later read of the same edit (same ``edit_date``) that carries
        the flag fills it. That writes an unknown value beside the same date and
        overwrites nothing the archive captured.
        """
        if edit_hide is None or getattr(existing, "edit_hide", None) is not None:
            return False
        edit_date = _strip_tz(edit_date)
        return edit_date is not None and edit_date == _strip_tz(existing.edit_date)

    def _should_write_edit_hide(self, existing: Message, values: dict[str, Any], update_values: dict[str, Any]) -> bool:
        """edit_hide is Telegram's flag for the edit_date it came with.

        It is written when that date is written and differs from the stored
        one (a source with no flag, an import, writes NULL there: unknown, not
        "shown"), or when it fills an unknown flag for the same date. A known
        flag is never replaced beside an unchanged date.
        """
        if "edit_date" in update_values and _strip_tz(update_values["edit_date"]) != _strip_tz(existing.edit_date):
            return True
        return self._fills_unknown_edit_hide(existing, values.get("edit_date"), values.get("edit_hide"))

    def _older_read_text_to_keep(self, existing: Message, message_data: dict[str, Any], values: dict[str, Any]) -> bool:
        """True when a read from Telegram saw text the archive already replaced.

        The backup reads a message, then processes the rest of its batch before
        writing. An edit in that window reaches the listener, which stores the
        newer text with its edit_date first. The batch then brings the older
        text with no edit_date (or an older one), and the upsert rightly keeps
        the newer text. That older text is still something the archive read from
        Telegram, so it is kept as a version.

        Only writers that set ``keeps_older_text`` (the backup's own reads)
        qualify: an import renders text its own way, and a rendering difference
        must never become a version.
        """
        if not message_data.get("keeps_older_text"):
            return False
        new_text = values.get("text")
        if new_text is None or new_text == existing.text:
            return False
        if self._should_apply_upsert_text(existing, values):
            return False
        old_edit_date = _strip_tz(existing.edit_date)
        if old_edit_date is None:
            return False
        new_edit_date = _strip_tz(values.get("edit_date"))
        return new_edit_date is None or new_edit_date < old_edit_date

    def _is_upsert_formatting_edit(
        self, existing: Message, message_data: dict[str, Any], values: dict[str, Any]
    ) -> bool:
        """True when a read from Telegram shows an edit that changed only the formatting.

        Same text, other formatting, and an ``edit_date`` newer than the
        archived one, in an edit Telegram shows (a hidden edit is a reaction).
        Only formatting the archive knows is compared
        (``_known_formatting_changes``): a row archived before formatting was
        captured has its formatting filled, not versioned. Only reads from
        Telegram qualify: an import renders formatting its own way, and a
        rendering difference is not an edit.
        """
        if message_data.get("version_source") not in _TELEGRAM_READ_SOURCES:
            return False
        if values.get("text") != existing.text or values.get("edit_hide"):
            return False
        new_edit_date = _strip_tz(values.get("edit_date"))
        old_edit_date = _strip_tz(existing.edit_date)
        if new_edit_date is None or (old_edit_date is not None and new_edit_date <= old_edit_date):
            return False
        if _parsed_raw_data(values.get("raw_data")) is None:
            return False
        return _known_formatting_changes(
            existing.raw_data, _formatting_of(values.get("raw_data")), _rich_message_of(values.get("raw_data"))
        )

    @staticmethod
    def _is_upsert_media_edit(existing: Message, message_data: dict[str, Any], values: dict[str, Any]) -> bool:
        """True when this read's edit replaced the message's media (``media_replaced``).

        The backup sets the flag when ``keep_replaced_media`` kept the old media
        as a version for this read. The replacement already kept the text shown
        beside the old media; the edit's date moves here, as the listener and
        the sync move it with ``update_message_text(media_changed=True)``.
        """
        if not message_data.get("media_replaced"):
            return False
        new_edit_date = _strip_tz(values.get("edit_date"))
        old_edit_date = _strip_tz(existing.edit_date)
        return new_edit_date is not None and (old_edit_date is None or new_edit_date > old_edit_date)

    def _pending_update_values(
        self, existing: Message, message_data: dict[str, Any], values: dict[str, Any]
    ) -> dict[str, Any]:
        """Columns an upsert would actually change on ``existing`` (may be empty).

        Applies the text/edit_date gating policy, then drops every key whose value
        already matches the row, so re-scanning an unchanged message performs no
        write at all. Deliberate scope note: when text is withheld (older or
        no-evidence source), remaining metadata still refreshes from the incoming
        payload. The exception is sender_name: once nonblank, that capture-time
        snapshot is immutable.
        """
        update_values = _message_conflict_update_values(message_data, values)
        text_applied = self._should_apply_upsert_text(existing, values)
        formatting_edit = not text_applied and self._is_upsert_formatting_edit(existing, message_data, values)
        media_edit = (
            not text_applied and not formatting_edit and self._is_upsert_media_edit(existing, message_data, values)
        )
        if text_applied:
            if values.get("edit_date") is None and existing.edit_date is not None:
                # Text change arrived without edit evidence (e.g. late hydration):
                # keep the existing edit_date rather than nulling it.
                update_values.pop("edit_date", None)
        elif formatting_edit or media_edit:
            # The text is the same; the edit's date moves, as for a text edit,
            # so the version it supersedes keeps its own date.
            update_values.pop("text", None)
        else:
            update_values.pop("text", None)
            update_values.pop("edit_date", None)
        if not self._should_write_edit_hide(existing, values, update_values):
            update_values.pop("edit_hide", None)

        # raw_data carries capture-time extras (album grouped_id, service payloads,
        # formatting entities, group->supergroup migration pointers). A source
        # with no extras serialises to "{}", which is not evidence the archived
        # blob should be emptied: no information never overwrites information.
        if not _has_raw_payload(values.get("raw_data")) and _has_raw_payload(getattr(existing, "raw_data", None)):
            update_values.pop("raw_data", None)

        # Formatting belongs to the text it came with. An edit moves the old
        # formatting into the version it supersedes and writes the new one; any
        # other write keeps the archived formatting and only fills a missing key.
        # A read with no extras still says the new text has no formatting: the
        # archived extras stay and the old formatting goes.
        archived_raw_data = getattr(existing, "raw_data", None)
        if formatting_edit:
            if _has_raw_payload(values.get("raw_data")):
                update_values["raw_data"] = values["raw_data"]
            else:
                update_values["raw_data"] = _with_formatting_of(archived_raw_data, values.get("raw_data") or "{}")
        elif text_applied:
            if (
                not _has_raw_payload(values.get("raw_data"))
                and _has_raw_payload(archived_raw_data)
                and _parsed_raw_data(archived_raw_data) is not None
            ):
                update_values["raw_data"] = _with_formatting_of(archived_raw_data, values.get("raw_data") or "{}")
        elif "raw_data" in update_values:
            update_values["raw_data"] = _keep_archived_formatting(archived_raw_data, update_values["raw_data"])

        # The poll and the link preview keep their first capture. A read that
        # carried nothing else leaves the archived payload as it is.
        if "raw_data" in update_values:
            incoming_raw_data = update_values["raw_data"]
            pinned = _keep_archived_snapshot_keys(archived_raw_data, incoming_raw_data)
            if (
                _has_raw_payload(incoming_raw_data)
                and not _has_raw_payload(pinned)
                and _has_raw_payload(archived_raw_data)
            ):
                update_values.pop("raw_data")
            else:
                update_values["raw_data"] = pinned

        # Sender names are capture-time snapshots. A missing/blank snapshot may
        # be hydrated once, but a nonblank archived value is immutable.
        if _is_nonblank_text(getattr(existing, "sender_name", None)) or not _is_nonblank_text(
            values.get("sender_name")
        ):
            update_values.pop("sender_name", None)

        changed = {}
        for key, value in update_values.items():
            if key in ("id", "chat_id"):
                continue
            if getattr(existing, key, None) != value:
                changed[key] = value
        return changed

    async def _apply_existing_message_update(
        self,
        session,
        message_data: dict[str, Any],
        values: dict[str, Any],
    ) -> None:
        # Fast path: a lock-free read to detect the common re-scan case of a fully
        # unchanged message, so full re-backups don't pay the write lock + extra
        # statements per row. The definitive decision is re-made under the lock
        # below; skipping here is safe because a concurrent writer that changes the
        # row after our snapshot has, by definition, applied data at least as new
        # as ours.
        snapshot = await self._load_message_snapshot(session, values["chat_id"], values["id"])
        if snapshot is None:
            logger.debug("Upsert no-op: message row vanished during conflict resolution")
            return
        source = message_data.get("version_source")
        snapshot_values = _without_text_cut_short(snapshot, message_data, values)
        # A poll or link preview in another state than the newest kept adds a
        # message_snapshots row; only reads from Telegram count (an import
        # renders its own way). A missing first capture is filled either way.
        observed = _observed_snapshot_states(values.get("raw_data"))
        snapshot_rows: list[tuple[str, dict]] = []
        snapshot_fills: dict[str, dict] = {}
        if observed:
            newest = await self._newest_snapshot_states(session, values["chat_id"], values["id"])
            snapshot_rows, snapshot_fills = _snapshot_plan(snapshot.raw_data, newest, observed)
            if source not in _TELEGRAM_READ_SOURCES:
                snapshot_rows = []
        if (
            not self._pending_update_values(snapshot, message_data, snapshot_values)
            and not self._older_read_text_to_keep(snapshot, message_data, snapshot_values)
            and not snapshot_rows
            and not snapshot_fills
        ):
            return

        existing = await self._load_message_for_update(session, values["chat_id"], values["id"])
        if existing is None:
            logger.debug("Upsert no-op: message row vanished during conflict resolution")
            return

        # Against the locked row: another writer may have changed its text since the snapshot.
        values = _without_text_cut_short(existing, message_data, values)
        if observed:
            # Decided again under the row lock: another writer may have added a state.
            newest = await self._newest_snapshot_states(session, existing.chat_id, existing.id)
            snapshot_rows, snapshot_fills = _snapshot_plan(existing.raw_data, newest, observed)
            if source not in _TELEGRAM_READ_SOURCES:
                snapshot_rows = []
        if self._older_read_text_to_keep(existing, message_data, values):
            await self._record_message_version(
                session=session,
                chat_id=existing.chat_id,
                message_id=existing.id,
                text=values["text"],
                date=_version_date(values["date"], values.get("edit_date"), values.get("edit_hide")),
                entities=_formatting_of(values.get("raw_data")),
                rich_message=_rich_message_of(values.get("raw_data")),
                source=source,
            )

        formatting_edit = not self._should_apply_upsert_text(existing, values) and self._is_upsert_formatting_edit(
            existing, message_data, values
        )
        update_values = self._pending_update_values(existing, message_data, values)
        await self._insert_snapshot_rows(session, existing.chat_id, existing.id, snapshot_rows, source=source)
        if snapshot_fills:
            update_values["raw_data"] = _with_snapshot_fills(
                update_values.get("raw_data", existing.raw_data), snapshot_fills
            )
        if not update_values:
            return
        if "text" in update_values or formatting_edit:
            await self._record_superseded_version(session, existing, source)
        await session.execute(
            update(Message)
            .where(and_(Message.chat_id == values["chat_id"], Message.id == values["id"]))
            .values(**update_values)
        )

    async def _newest_snapshot_states(self, session, chat_id: int, message_id: int) -> dict[str, dict]:
        """The newest kept state of each snapshot kind of one message (``message_snapshots``)."""
        result = await session.execute(
            select(MessageSnapshot.kind, MessageSnapshot.payload)
            .where(and_(MessageSnapshot.chat_id == chat_id, MessageSnapshot.message_id == message_id))
            .order_by(MessageSnapshot.id.desc())
        )
        newest: dict[str, dict] = {}
        for row in result:
            if row.kind in newest:
                continue
            payload = _parsed_raw_data(row.payload)
            if payload:
                newest[row.kind] = payload
        return newest

    @staticmethod
    async def _insert_snapshot_rows(
        session, chat_id: int, message_id: int, rows: list[tuple[str, dict]], *, source: str | None
    ) -> None:
        """Add the ``message_snapshots`` rows ``_snapshot_plan`` decided on, observed now."""
        if not rows:
            return
        observed_at = utcnow_naive()
        await session.execute(
            insert(MessageSnapshot),
            [
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "kind": kind,
                    "payload": json.dumps(payload),
                    "observed_at": observed_at,
                    "source": source,
                }
                for kind, payload in rows
            ],
        )

    @retry_on_locked()
    async def record_message_snapshots(
        self,
        chat_id: int,
        message_id: int,
        observed: dict[str, dict],
        *,
        source: str,
    ) -> list[str] | None:
        """Keep a poll's or a link preview's state when it differs from the newest kept.

        ``observed`` maps a snapshot kind (``poll``, ``preview``) to the state a
        read shows, in ``raw_data`` shape; a poll state may hold the results
        alone. Returns the kinds a row was added for (empty when nothing
        changed), or None when the message is not archived. The listener's edit
        events and poll updates and the sync's reads come here; the backup's
        reads go through the message upsert, which applies the same plan.
        """
        observed = {kind: state for kind, state in (observed or {}).items() if kind in SNAPSHOT_RAW_KEYS and state}
        if not observed:
            return []
        async with self.db_manager.async_session_factory() as session:
            snapshot = await self._load_message_snapshot(session, chat_id, message_id)
            if snapshot is None:
                return None
            newest = await self._newest_snapshot_states(session, chat_id, message_id)
            rows, fills = _snapshot_plan(snapshot.raw_data, newest, observed)
            if not rows and not fills:
                return []
            existing = await self._load_message_for_update(session, chat_id, message_id)
            if existing is None:
                return None
            newest = await self._newest_snapshot_states(session, chat_id, message_id)
            rows, fills = _snapshot_plan(existing.raw_data, newest, observed)
            await self._insert_snapshot_rows(session, chat_id, message_id, rows, source=source)
            if fills:
                await session.execute(
                    update(Message)
                    .where(and_(Message.chat_id == chat_id, Message.id == message_id))
                    .values(raw_data=_with_snapshot_fills(existing.raw_data, fills))
                )
            await session.commit()
            return [kind for kind, _ in rows]

    async def find_poll_messages(self, poll_id: int) -> list[tuple[int, int, int | None]]:
        """The (chat_id, message_id, reply_to_top_id) of every archived message holding this poll.

        Telegram's ``UpdateMessagePoll`` names the poll, not the message, and a
        forwarded poll is the same poll in every chat it reached. The poll's id
        sits in ``raw_data["poll"]["id"]``; the text match narrows the rows and
        each one is then checked on its parsed ``raw_data``. It scans the
        messages table, so the listener caches the answer per poll.
        """
        poll_id = int(poll_id)
        async with self.db_manager.async_session_factory() as session:
            result = await session.execute(
                select(Message.chat_id, Message.id, Message.reply_to_top_id, Message.raw_data).where(
                    and_(
                        Message.raw_data.like('%"poll"%'),
                        Message.raw_data.like(f'%"id": {poll_id}%'),
                    )
                )
            )
            rows = result.all()
        found = []
        for row in rows:
            poll = (_parsed_raw_data(row.raw_data) or {}).get("poll")
            if isinstance(poll, dict) and poll.get("id") == poll_id:
                found.append((row.chat_id, row.id, row.reply_to_top_id))
        return found

    async def _insert_or_update_message(self, session, message_data: dict[str, Any]) -> None:
        values = self._message_values(message_data)
        result = await session.execute(self._insert_message_stmt(values))
        if result.rowcount:
            return

        await self._apply_existing_message_update(session, message_data, values)

    @retry_on_locked()
    async def insert_message(self, message_data: dict[str, Any]) -> None:
        """Insert a message record.

        v6.0.0: media_type, media_id, media_path removed - use insert_media() separately.
        """
        async with self.db_manager.async_session_factory() as session:
            await self._insert_or_update_message(session, message_data)
            await session.commit()

    @retry_on_locked()
    async def insert_messages_batch(self, messages_data: list[dict[str, Any]]) -> None:
        """Insert multiple message records in a single transaction.

        v6.0.0: media_type, media_id, media_path removed - use insert_media() separately.
        """
        if not messages_data:
            return

        async with self.db_manager.async_session_factory() as session:
            for m in messages_data:
                await self._insert_or_update_message(session, m)

            await session.commit()

    def _chat_search_filters(
        self,
        stmt,
        *,
        search: str | None,
        topic_id: int | None,
        deleted_only: bool,
        edited_only: bool,
        date_from: datetime | None,
        date_to: datetime | None,
    ):
        """Apply the chat message list's filters (search, topic, kept deletions,
        edits, date range) to ``stmt``.

        One builder for the messages page and its count, so the viewer's
        "1 of N" can never describe a different result set than the rows.
        """
        # v6.2.0: Filter by forum topic.
        # General topic (topic_id=1) must include pre-forum messages that have
        # NULL reply_to_top_id as well as messages with an explicit value of 1.
        # coalesce(reply_to_top_id, 1) == topic_id keeps non-General topics
        # strict (NULL coalesces to 1, which only matches topic_id=1).
        if topic_id is not None:
            stmt = stmt.where(func.coalesce(Message.reply_to_top_id, 1) == topic_id)

        # The viewer's "Deleted only" list: the kept deletions of this chat.
        if deleted_only:
            stmt = stmt.where(Message.is_deleted == 1)

        # The viewer's "Edited only" list: what the bubble marks as edited.
        if edited_only:
            stmt = stmt.where(self._edited_predicate())

        if search:
            digits_only = re.sub(r"[^\d]", "", search)
            is_numeric = (
                bool(digits_only) and len(digits_only) >= 3 and bool(re.match(r"^[\d,.\s]+$", search.strip()))
            )
            if is_numeric:
                normalized = func.replace(func.replace(func.replace(Message.text, ",", ""), ".", ""), " ", "")
                stmt = stmt.where(normalized.contains(digits_only))
            else:
                escaped = search.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
                stmt = stmt.where(Message.text.ilike(f"%{escaped}%", escape="\\"))

        # Date range filtering (applies on top of any pagination mode)
        if date_from is not None:
            stmt = stmt.where(Message.date >= date_from)
        if date_to is not None:
            stmt = stmt.where(Message.date <= date_to)
        return stmt

    async def count_messages_for_search(
        self,
        chat_id: int,
        *,
        search: str | None = None,
        topic_id: int | None = None,
        deleted_only: bool = False,
        edited_only: bool = False,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
    ) -> int:
        """Count the messages ``get_messages_paginated`` returns for these filters.

        The same WHERE clause (``_chat_search_filters``) over distinct messages of
        the chat, so the viewer's "1 of N" counts exactly the rows it pages.
        """
        async with self.db_manager.async_session_factory() as session:
            stmt = select(func.count(func.distinct(Message.id))).where(Message.chat_id == chat_id)
            stmt = self._chat_search_filters(
                stmt,
                search=search,
                topic_id=topic_id,
                deleted_only=deleted_only,
                edited_only=edited_only,
                date_from=date_from,
                date_to=date_to,
            )
            return int((await session.execute(stmt)).scalar_one())

    async def get_messages_paginated(
        self,
        chat_id: int,
        limit: int = 50,
        offset: int = 0,
        search: str | None = None,
        before_date: datetime | None = None,
        before_id: int | None = None,
        after_date: datetime | None = None,
        after_id: int | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        topic_id: int | None = None,
        deleted_only: bool = False,
        edited_only: bool = False,
    ) -> list[dict[str, Any]]:
        """
        Get messages with user info and media info for web viewer.

        v6.0.0: Media is now returned as a nested object from the media table.
        v6.2.0: Added topic_id filter for forum topic messages.

        Supports three pagination modes:
        1. Offset-based (legacy): Uses offset parameter - slower for large offsets
        2. Cursor backward: Uses before_date/before_id - O(1), older messages
        3. Cursor forward: Uses after_date/after_id - O(1), newer messages

        Args:
            chat_id: Chat ID
            limit: Maximum messages to return
            offset: Pagination offset (used only if no cursor provided)
            search: Optional text search filter
            before_date: Cursor - get messages before this date (backward)
            before_id: Cursor - tiebreaker for same-date messages (backward)
            after_date: Cursor - get messages after this date (forward)
            after_id: Cursor - tiebreaker for same-date messages (forward)
            date_from: Filter - only messages on or after this date
            date_to: Filter - only messages on or before this date
            topic_id: Optional forum topic ID to filter messages by thread
            deleted_only: Keep only the rows deleted in Telegram that the archive
                kept (``is_deleted=1``). A read-only narrowing that combines with
                every other filter and cursor.
            edited_only: Keep only the edited rows (``_edited_predicate``): marked
                edited by Telegram, or with an earlier version kept. Combines like
                ``deleted_only``.

        Returns:
            List of message dictionaries with user and media info. Every row
            carries ``version_count`` and ``snapshots`` (``_attach_history_counts``).
        """
        async with self.db_manager.async_session_factory() as session:
            # Build query with joins - v6.0.0: join on composite key
            stmt = (
                select(
                    Message,
                    User.first_name,
                    User.last_name,
                    User.username,
                    User.account_deleted_at.label("sender_account_deleted_at"),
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
                .outerjoin(User, Message.sender_id == User.id)
                .outerjoin(Media, and_(Media.message_id == Message.id, Media.chat_id == Message.chat_id))
                .where(Message.chat_id == chat_id)
            )

            stmt = self._chat_search_filters(
                stmt,
                search=search,
                topic_id=topic_id,
                deleted_only=deleted_only,
                edited_only=edited_only,
                date_from=date_from,
                date_to=date_to,
            )

            # Cursor-based pagination (preferred - O(1) performance)
            if before_date is not None:
                # Use composite cursor: (date, id) for deterministic ordering
                # Messages with same date are ordered by id DESC
                if before_id is not None:
                    stmt = stmt.where(
                        or_(Message.date < before_date, and_(Message.date == before_date, Message.id < before_id))
                    )
                else:
                    stmt = stmt.where(Message.date < before_date)
                stmt = stmt.order_by(Message.date.desc(), Message.id.desc()).limit(limit)
            elif after_date is not None:
                # Forward cursor: get messages NEWER than cursor
                if after_id is not None:
                    stmt = stmt.where(
                        or_(Message.date > after_date, and_(Message.date == after_date, Message.id > after_id))
                    )
                else:
                    stmt = stmt.where(Message.date > after_date)
                # Forward: oldest first so we get the NEXT messages chronologically
                stmt = stmt.order_by(Message.date.asc(), Message.id.asc()).limit(limit)
            else:
                # Offset-based pagination (legacy fallback)
                stmt = stmt.order_by(Message.date.desc()).limit(limit).offset(offset)

            result = await session.execute(stmt)
            messages = []

            for row in result:
                msg = self._message_to_dict(row.Message)
                msg["first_name"] = row.first_name
                msg["last_name"] = row.last_name
                msg["username"] = row.username
                msg["sender_account_deleted_at"] = row.sender_account_deleted_at

                # v6.0.0: Media as nested object
                if row.media_type:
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
                else:
                    msg["media"] = None

                # Parse raw_data JSON
                if msg.get("raw_data"):
                    try:
                        msg["raw_data"] = json.loads(msg["raw_data"])
                    except:
                        msg["raw_data"] = {}

                messages.append(msg)

            await self._attach_history_counts(session, chat_id, messages)

            # Get reply texts and reactions for each message
            for msg in messages:
                if msg.get("reply_to_msg_id") and not msg.get("reply_to_text"):
                    reply_result = await session.execute(
                        select(Message.text).where(
                            and_(Message.chat_id == chat_id, Message.id == msg["reply_to_msg_id"])
                        )
                    )
                    reply_text = reply_result.scalar_one_or_none()
                    if reply_text:
                        msg["reply_to_text"] = reply_text[:100]

                # Get reactions
                reactions = await self.get_reactions(msg["id"], chat_id)
                reactions_by_emoji = {}
                for reaction in reactions:
                    emoji = reaction["emoji"]
                    if emoji not in reactions_by_emoji:
                        reactions_by_emoji[emoji] = {"emoji": emoji, "count": 0, "user_ids": []}
                    reactions_by_emoji[emoji]["count"] += reaction.get("count", 1)
                    if reaction.get("user_id"):
                        reactions_by_emoji[emoji]["user_ids"].append(reaction["user_id"])
                msg["reactions"] = list(reactions_by_emoji.values())

            return messages

    async def _attach_history_counts(self, session, chat_id: int, messages: list[dict[str, Any]]) -> None:
        """Set ``version_count`` (earlier versions kept) and ``snapshots`` (the newest
        later poll and link-preview state) on each row of a page, in a few grouped reads."""
        message_ids = [msg["id"] for msg in messages]
        version_counts: dict[int, int] = {}
        if message_ids:
            count_stmt = (
                select(MessageVersion.message_id, func.count(MessageVersion.id).label("version_count"))
                .where(and_(MessageVersion.chat_id == chat_id, MessageVersion.message_id.in_(message_ids)))
                .group_by(MessageVersion.message_id)
            )
            count_result = await session.execute(count_stmt)
            version_counts = {row.message_id: int(row.version_count or 0) for row in count_result}
        newest_snapshots = await self._newest_snapshots_of_page(session, chat_id, message_ids)
        for msg in messages:
            msg["version_count"] = version_counts.get(msg["id"], 0)
            msg["snapshots"] = self._snapshots_for_row(msg, newest_snapshots.get(msg["id"], {}))

    @staticmethod
    def _marked_edited_predicate():
        """Telegram marks a message edited: ``edit_date`` set and ``edit_hide`` not.

        Telegram bumps ``edit_date`` for a reaction-only change and sets
        ``edit_hide`` to say that edit is not to be shown; NULL (a row from
        before the flag was kept) reads as shown.
        """
        return and_(Message.edit_date.isnot(None), func.coalesce(Message.edit_hide, 0) == 0)

    @classmethod
    def _edited_predicate(cls):
        """A message counts as edited when Telegram marks it or the archive kept an
        earlier version of it. Either alone happens: a message first captured after
        its edit is marked and has no version, and a late-hydrated empty text keeps
        a version with no mark. It is the viewer's rule for the pencil in a bubble,
        so the chat's count, the "Edited only" list and the marked bubbles agree."""
        kept = exists().where(
            MessageVersion.chat_id == Message.chat_id,
            MessageVersion.message_id == Message.id,
        )
        return or_(cls._marked_edited_predicate(), kept)

    async def get_messages_around(
        self,
        chat_id: int,
        msg_id: int,
        count: int = 50,
    ) -> dict[str, Any]:
        """
        Get messages around a target message for permalink navigation.

        Fetches count/2 messages before and after the target message's date,
        returning them with boundary flags for bidirectional loading.

        Args:
            chat_id: Chat ID
            msg_id: Target message ID
            count: Total number of messages to return (split evenly before/after)

        Returns:
            Dict with messages list and boundary flags, or empty dict if not found
        """
        half = count // 2
        async with self.db_manager.async_session_factory() as session:
            # Step 1: Find target message date
            target_result = await session.execute(
                select(Message.date).where(
                    and_(Message.chat_id == chat_id, Message.id == msg_id)
                )
            )
            target_date = target_result.scalar_one_or_none()
            if target_date is None:
                return {}

            # Base select with joins (same as get_messages_paginated)
            base_stmt = (
                select(
                    Message,
                    User.first_name,
                    User.last_name,
                    User.username,
                    User.account_deleted_at.label("sender_account_deleted_at"),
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
                .outerjoin(User, Message.sender_id == User.id)
                .outerjoin(
                    Media,
                    and_(
                        Media.message_id == Message.id,
                        Media.chat_id == Message.chat_id,
                    ),
                )
                .where(Message.chat_id == chat_id)
            )

            # Step 2: Get messages before target (older), ordered newest-first
            before_stmt = (
                base_stmt.where(
                    or_(
                        Message.date < target_date,
                        and_(Message.date == target_date, Message.id < msg_id),
                    )
                )
                .order_by(Message.date.desc(), Message.id.desc())
                .limit(half)
            )

            # Step 3: Get target + messages after (newer), ordered oldest-first
            after_stmt = (
                base_stmt.where(
                    or_(
                        Message.date > target_date,
                        and_(Message.date == target_date, Message.id >= msg_id),
                    )
                )
                .order_by(Message.date.asc(), Message.id.asc())
                .limit(half)
            )

            before_result = await session.execute(before_stmt)
            after_result = await session.execute(after_stmt)

            # Combine: before (reversed to chronological) + after
            before_rows = list(before_result)
            after_rows = list(after_result)
            all_rows = list(reversed(before_rows)) + after_rows

            messages = []
            for row in all_rows:
                msg = self._message_to_dict(row.Message)
                msg["first_name"] = row.first_name
                msg["last_name"] = row.last_name
                msg["username"] = row.username
                msg["sender_account_deleted_at"] = row.sender_account_deleted_at

                if row.media_type:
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
                else:
                    msg["media"] = None

                if msg.get("raw_data"):
                    try:
                        msg["raw_data"] = json.loads(msg["raw_data"])
                    except Exception:
                        msg["raw_data"] = {}

                messages.append(msg)

            # The same edit and snapshot facts as a page, so a jump keeps the pencil.
            await self._attach_history_counts(session, chat_id, messages)

            # Enrich with reply texts and reactions
            for msg in messages:
                if msg.get("reply_to_msg_id") and not msg.get("reply_to_text"):
                    reply_result = await session.execute(
                        select(Message.text).where(
                            and_(
                                Message.chat_id == chat_id,
                                Message.id == msg["reply_to_msg_id"],
                            )
                        )
                    )
                    reply_text = reply_result.scalar_one_or_none()
                    if reply_text:
                        msg["reply_to_text"] = reply_text[:100]

                reactions = await self.get_reactions(msg["id"], chat_id)
                reactions_by_emoji: dict[str, dict] = {}
                for reaction in reactions:
                    emoji = reaction["emoji"]
                    if emoji not in reactions_by_emoji:
                        reactions_by_emoji[emoji] = {
                            "emoji": emoji,
                            "count": 0,
                            "user_ids": [],
                        }
                    reactions_by_emoji[emoji]["count"] += reaction.get("count", 1)
                    if reaction.get("user_id"):
                        reactions_by_emoji[emoji]["user_ids"].append(
                            reaction["user_id"]
                        )
                msg["reactions"] = list(reactions_by_emoji.values())

            return {
                "messages": messages,
                "has_more_older": len(before_rows) == half,
                "has_more_newer": len(after_rows) == half,
                "target_msg_id": msg_id,
            }

    async def get_messages_by_date_range(
        self, chat_id: int | None = None, start_date: datetime | None = None, end_date: datetime | None = None
    ) -> list[dict[str, Any]]:
        """Get messages within a date range."""
        async with self.db_manager.async_session_factory() as session:
            stmt = select(Message)

            conditions = []
            if chat_id:
                conditions.append(Message.chat_id == chat_id)
            if start_date:
                conditions.append(Message.date >= start_date)
            if end_date:
                conditions.append(Message.date <= end_date)

            if conditions:
                stmt = stmt.where(and_(*conditions))

            stmt = stmt.order_by(Message.date.asc())

            result = await session.execute(stmt)
            return [self._message_to_dict(m) for m in result.scalars()]

    async def find_message_by_date(self, chat_id: int, target_date: datetime) -> dict[str, Any] | None:
        """Find the first message on or after a specific date."""
        async with self.db_manager.async_session_factory() as session:
            stmt = (
                select(Message)
                .where(and_(Message.chat_id == chat_id, Message.date >= target_date))
                .order_by(Message.date.asc())
                .limit(1)
            )
            result = await session.execute(stmt)
            message = result.scalar_one_or_none()
            return self._message_to_dict(message) if message else None

    async def get_message_dates(
        self,
        chat_id: int,
        day_ranges: list[tuple[str, datetime, datetime]],
        topic_id: int | None = None,
    ) -> list[str]:
        """Return which of the requested local-calendar days contain messages.

        ``day_ranges`` is a list of ``(date_str, utc_start, utc_end)`` where the
        UTC bounds are the day's local midnight boundaries already converted to
        UTC by the caller (so timezone handling stays in the route). One EXISTS
        branch per day is UNION ALL-ed into a single round trip.
        """
        if not day_ranges:
            return []

        branches = []
        for day, utc_start, utc_end in day_ranges:
            conditions = [
                Message.chat_id == chat_id,
                Message.date >= utc_start,
                Message.date < utc_end,
            ]
            if topic_id is not None:
                conditions.append(func.coalesce(Message.reply_to_top_id, 1) == topic_id)
            branches.append(
                select(literal(day).label("day")).where(exists(select(1).where(*conditions)))
            )

        async with self.db_manager.async_session_factory() as session:
            result = await session.execute(union_all(*branches))
            return sorted(set(result.scalars().all()))

    async def find_message_by_date_with_joins(self, chat_id: int, target_date: datetime) -> dict[str, Any] | None:
        """
        Find message by date with full user/media joins for web viewer.

        v6.0.0: Media is now returned as a nested object from the media table.

        Args:
            chat_id: Chat ID
            target_date: Target date to find message for

        Returns:
            Message dictionary with user and media info, or None
        """
        async with self.db_manager.async_session_factory() as session:
            base_stmt = (
                select(
                    Message,
                    User.first_name,
                    User.last_name,
                    User.username,
                    User.account_deleted_at.label("sender_account_deleted_at"),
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
                .outerjoin(User, Message.sender_id == User.id)
                .outerjoin(Media, and_(Media.message_id == Message.id, Media.chat_id == Message.chat_id))
                .where(Message.chat_id == chat_id)
            )

            # Try on or after target date
            stmt = base_stmt.where(Message.date >= target_date).order_by(Message.date.asc()).limit(1)
            result = await session.execute(stmt)
            row = result.first()

            if not row:
                # Try before target date
                stmt = base_stmt.where(Message.date < target_date).order_by(Message.date.desc()).limit(1)
                result = await session.execute(stmt)
                row = result.first()

            if not row:
                # Try first message in chat
                stmt = base_stmt.order_by(Message.date.asc()).limit(1)
                result = await session.execute(stmt)
                row = result.first()

            if not row:
                return None

            msg = self._message_to_dict(row.Message)
            msg["first_name"] = row.first_name
            msg["last_name"] = row.last_name
            msg["username"] = row.username
            msg["sender_account_deleted_at"] = row.sender_account_deleted_at

            # v6.0.0: Media as nested object
            if row.media_type:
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
            else:
                msg["media"] = None

            # Parse raw_data
            if msg.get("raw_data"):
                try:
                    msg["raw_data"] = json.loads(msg["raw_data"])
                except:
                    msg["raw_data"] = {}

            # Get reply text
            if msg.get("reply_to_msg_id") and not msg.get("reply_to_text"):
                reply_result = await session.execute(
                    select(Message.text).where(and_(Message.chat_id == chat_id, Message.id == msg["reply_to_msg_id"]))
                )
                reply_text = reply_result.scalar_one_or_none()
                if reply_text:
                    msg["reply_to_text"] = reply_text[:100]

            # Get reactions
            reactions = await self.get_reactions(msg["id"], chat_id)
            reactions_by_emoji = {}
            for reaction in reactions:
                emoji = reaction["emoji"]
                if emoji not in reactions_by_emoji:
                    reactions_by_emoji[emoji] = {"emoji": emoji, "count": 0, "user_ids": []}
                reactions_by_emoji[emoji]["count"] += reaction.get("count", 1)
                if reaction.get("user_id"):
                    reactions_by_emoji[emoji]["user_ids"].append(reaction["user_id"])
            msg["reactions"] = list(reactions_by_emoji.values())

            return msg

    async def _message_media_files(self, session, chat_id: int, message_ids: list[int]) -> list[tuple]:
        """``(file_path, file_name, content_hash)`` of every file these messages' media names.

        Both the current media (``media``) and the earlier media an edit
        replaced (``media_versions``), read before their rows are deleted.
        """
        if not message_ids:
            return []
        files: list[tuple] = []
        for model in (Media, MediaVersion):
            rows = await session.execute(
                select(model.file_path, model.file_name, model.content_hash).where(
                    and_(
                        model.chat_id == chat_id,
                        model.message_id.in_(message_ids),
                        model.file_path.is_not(None),
                    )
                )
            )
            files.extend(tuple(row) for row in rows.all())
        return files

    @staticmethod
    def _remove_cached_thumbnails(root: str, relative: str) -> None:
        """Drop the viewer's cached thumbnails of a removed media file (best effort).

        The viewer caches them at a path derived from the file's path under the
        media root (``src.web.thumbnails.cached_thumbnail_paths``). A cache file
        shared by a same-stem file in that folder is only regenerated on demand.
        """
        try:
            from ..web.thumbnails import cached_thumbnail_paths
        except ImportError:
            return
        for path in cached_thumbnail_paths(Path(root), relative):
            try:
                path.unlink(missing_ok=True)
            except OSError as e:
                logger.debug(f"Failed to delete a cached thumbnail: {type(e).__name__}")

    async def _remove_unreferenced_media_files(self, files: list[tuple], media_base_path: str | None) -> int:
        """Remove the files of deleted media rows that no row names any more; how many went.

        For a hard delete: the current media and the earlier media an edit
        replaced. Called after the rows are gone (rows first, files second). A file stays
        when any ``media`` or ``media_versions`` row still names it, in any of
        the forms a path is stored in (absolute, or relative to the media
        root), and a ``_shared`` blob also stays while a row names its file name
        or content hash. A chat-folder link is removed, never the ``_shared``
        file behind it. On a database error nothing is removed: a file is never
        removed on doubt. The viewer's cached thumbnails of a removed file under
        the media root go with it. Paths are never logged (they carry the chat folder).
        """
        if not files:
            return 0
        root = os.path.abspath(media_base_path or os.path.join(os.getenv("BACKUP_PATH", "/data/backups"), "media"))
        candidates: dict[str, set[str]] = {}
        relatives: dict[str, str] = {}
        blobs: dict[str, tuple[str, str | None]] = {}
        for stored, file_name, content_hash in files:
            relative = normalize_media_path(stored, root)
            if relative:
                resolved = os.path.join(root, *relative.split("/"))
            elif os.path.isabs(stored):
                resolved = stored
            else:
                continue
            forms = candidates.setdefault(resolved, set())
            forms.update({stored, resolved})
            if relative:
                forms.add(relative)
                relatives[resolved] = relative
            if os.path.basename(os.path.dirname(resolved)) == "_shared":
                blobs[resolved] = (file_name or os.path.basename(resolved), content_hash)
        try:
            named = await self.referenced_file_paths({form for forms in candidates.values() for form in forms})
            shared = await self.count_shared_blob_references(list(blobs.values())) if blobs else {}
        except Exception as e:
            logger.warning(f"Could not check which media files are still in use: {type(e).__name__}")
            return 0
        removed = 0
        for resolved, forms in candidates.items():
            if forms & named:
                continue
            if resolved in blobs and blobs[resolved][0] in shared:
                continue
            if not os.path.lexists(resolved) or (os.path.isdir(resolved) and not os.path.islink(resolved)):
                continue
            try:
                os.unlink(resolved)
                removed += 1
            except OSError as e:
                logger.warning(f"Failed to delete a media file: {type(e).__name__}")
                continue
            if resolved in relatives:
                self._remove_cached_thumbnails(root, relatives[resolved])
        if removed:
            logger.debug(f"Removed {removed} media file(s) no row names any more")
        return removed

    @retry_on_locked()
    async def delete_message(self, chat_id: int, message_id: int, media_base_path: str | None = None) -> None:
        """Delete a specific message and its media, files included (``DELETION_MODE=hard``).

        Rows first, files second: the files of the current media (``media``)
        and of the earlier media an edit replaced (``media_versions``) are
        removed after the rows are committed, unless another row still names
        them (``_remove_unreferenced_media_files``). The soft delete
        (``mark_message_deleted``) never touches files.
        ``media_base_path`` is the media root; by default ``$BACKUP_PATH/media``,
        as ``Config.media_path`` builds it.
        """
        async with self.db_manager.async_session_factory() as session:
            media_files = await self._message_media_files(session, chat_id, [message_id])
            # Delete previous versions
            await session.execute(
                delete(MessageVersion).where(
                    and_(MessageVersion.chat_id == chat_id, MessageVersion.message_id == message_id)
                )
            )
            # Delete the earlier media an edit replaced, and the later poll and preview states
            await session.execute(
                delete(MediaVersion).where(
                    and_(MediaVersion.chat_id == chat_id, MediaVersion.message_id == message_id)
                )
            )
            await session.execute(
                delete(MessageSnapshot).where(
                    and_(MessageSnapshot.chat_id == chat_id, MessageSnapshot.message_id == message_id)
                )
            )
            # Delete associated media
            await session.execute(delete(Media).where(and_(Media.chat_id == chat_id, Media.message_id == message_id)))
            # Delete reactions and their history (SQLite does not enforce the FK)
            await session.execute(
                delete(ReactionHistory).where(
                    and_(ReactionHistory.chat_id == chat_id, ReactionHistory.message_id == message_id)
                )
            )
            await session.execute(
                delete(Reaction).where(and_(Reaction.chat_id == chat_id, Reaction.message_id == message_id))
            )
            # Delete the message
            await session.execute(delete(Message).where(and_(Message.chat_id == chat_id, Message.id == message_id)))
            await session.commit()
            logger.debug(f"Deleted message {message_id} from chat {chat_id}")
        await self._remove_unreferenced_media_files(media_files, media_base_path)

    @retry_on_locked()
    async def delete_chat_edit_history(self, chat_id: int) -> None:
        """Delete a chat's earlier media (``media_versions``) and later poll/preview states (``message_snapshots``).

        For the chat cleanup that deletes a chat and its messages: these rows
        hang off the chat's messages, and SQLite does not cascade them.
        """
        async with self.db_manager.async_session_factory() as session:
            await session.execute(delete(MediaVersion).where(MediaVersion.chat_id == chat_id))
            await session.execute(delete(MessageSnapshot).where(MessageSnapshot.chat_id == chat_id))
            await session.commit()

    @retry_on_locked()
    async def mark_message_deleted(self, chat_id: int, message_id: int, deleted_at: datetime | None = None) -> None:
        """Mark a message as deleted on Telegram while keeping archive content."""
        deleted_at = _strip_tz(deleted_at) or utcnow_naive()
        async with self.db_manager.async_session_factory() as session:
            result = await session.execute(
                update(Message)
                .where(and_(Message.chat_id == chat_id, Message.id == message_id))
                .values(
                    is_deleted=1,
                    deleted_at=func.coalesce(Message.deleted_at, deleted_at),
                )
            )
            await session.commit()
            if result.rowcount:
                logger.debug(f"Marked message {message_id} as deleted")
            else:
                logger.debug(f"Soft-delete no-op: message {message_id} not in archive")

    async def delete_message_by_id_any_chat(self, message_id: int, media_base_path: str | None = None) -> bool:
        """
        Delete a message by ID when chat is unknown.

        This is used by the real-time listener when Telegram sends deletion
        events without specifying the chat (can happen in some edge cases).
        Rows first, files second, as ``delete_message``.

        Args:
            message_id: The message ID to delete
            media_base_path: The media root (default ``$BACKUP_PATH/media``)

        Returns:
            True if a message was deleted, False otherwise
        """
        media_files: list[tuple] = []
        async with self.db_manager.async_session_factory() as session:
            # First, find which chat(s) have this message
            result = await session.execute(select(Message.chat_id).where(Message.id == message_id))
            chat_ids = [row[0] for row in result.fetchall()]

            if not chat_ids:
                return False

            # Delete from all matching chats (usually just one)
            for chat_id in chat_ids:
                media_files.extend(await self._message_media_files(session, chat_id, [message_id]))
                # Delete the earlier media an edit replaced, and the later poll and preview states
                await session.execute(
                    delete(MediaVersion).where(
                        and_(MediaVersion.chat_id == chat_id, MediaVersion.message_id == message_id)
                    )
                )
                await session.execute(
                    delete(MessageSnapshot).where(
                        and_(MessageSnapshot.chat_id == chat_id, MessageSnapshot.message_id == message_id)
                    )
                )
                # Delete associated media
                await session.execute(
                    delete(Media).where(and_(Media.chat_id == chat_id, Media.message_id == message_id))
                )
                # Delete reactions and their history (SQLite does not enforce the FK)
                await session.execute(
                    delete(ReactionHistory).where(
                        and_(ReactionHistory.chat_id == chat_id, ReactionHistory.message_id == message_id)
                    )
                )
                await session.execute(
                    delete(Reaction).where(and_(Reaction.chat_id == chat_id, Reaction.message_id == message_id))
                )
                # Delete the message
                await session.execute(delete(Message).where(and_(Message.chat_id == chat_id, Message.id == message_id)))

            await session.commit()
            logger.debug(f"Deleted message {message_id} from {len(chat_ids)} chat(s)")
        await self._remove_unreferenced_media_files(media_files, media_base_path)
        return True

    @retry_on_locked()
    async def update_message_text(
        self,
        chat_id: int,
        message_id: int,
        new_text: str,
        edit_date: datetime | None,
        text_may_be_truncated: bool = False,
        *,
        edit_hide: int | None = None,
        formatting: dict[str, Any] | None = None,
        source: str | None = None,
        media_changed: bool = False,
    ) -> str:
        """Update a message's text and edit_date.

        Returns the outcome so callers can keep honest counters and only
        broadcast edits that actually changed the archive:
        ``"applied"`` | ``"noop"`` (already current / older evidence) |
        ``"not_found"`` (message not archived).

        ``text_may_be_truncated`` says ``new_text`` was rendered from a Rich
        Text Editor tree Telegram delivered cut short (``part=True``) and that
        could not be completed. When the archived text starts with it, it is
        that text cut short: the archive keeps its text and edit date and the
        edit is a no-op. Any other text is an edit as usual.

        ``edit_hide`` is Telegram's flag for that ``edit_date`` and is written
        beside it (None: the caller does not know it). ``source`` names the
        caller's path (``listener`` or ``sync``) on the version it writes.

        ``formatting`` is the formatting keys the event carries
        (``message_formatting``: ``entities``, ``raw_text``, ``rich_message``).
        With it an edit also replaces the archived formatting, and an edit that
        changed only the formatting is an edit too, when Telegram shows it and
        its ``edit_date`` is newer (or, from the listener, the same with other
        entities): it gets a version and moves ``edit_date``. Only formatting
        the archive knows is compared: a key the archived ``raw_data`` lacks is
        filled, with no version.

        ``media_changed`` says the same edit replaced the message's photo or
        file (``keep_replaced_media`` kept the old one): it is an edit even when
        the caption stayed the same, so it moves ``edit_date`` like a
        formatting-only edit does.

        An applied edit writes the version it supersedes first: the old text,
        its formatting and its date.
        """
        edit_date = _strip_tz(edit_date)
        entities = formatting.get("entities") if formatting is not None else None
        rich_message = formatting.get("rich_message") if formatting is not None else None
        async with self.db_manager.async_session_factory() as session:
            message = await self._load_message_for_update(session, chat_id, message_id)
            if message is None:
                logger.debug("Edit no-op: message not found in archive")
                return "not_found"

            if text_may_be_truncated and (message.text or "").startswith(new_text or ""):
                logger.debug("Edit no-op: the text may be truncated (it prefixes the archived text)")
                return "noop"

            entities_changed = False
            formatting_changed = False
            if formatting is not None and not edit_hide:
                raw = _parsed_raw_data(message.raw_data)
                entities_changed = (
                    raw is not None and "entities" in raw and (entities or None) != _formatting_of(raw)
                )
                formatting_changed = _known_formatting_changes(message.raw_data, entities, rich_message)
            # The same edit_date applies only to a live event with other
            # entities. A block tree also carries file references, which
            # Telegram refreshes, so a tree alone never counts at the same date.
            same_date_applies = source == "listener" and entities_changed
            if not self._should_apply_edit_text(
                message, new_text, edit_date, formatting_changed or (media_changed and not edit_hide), same_date_applies
            ):
                # Not an edit: the same text and formatting (a reaction moves
                # edit_date), an edit Telegram hides, or older evidence. The
                # archived formatting stays; a key the row never had is filled
                # when the text is the same, since it describes that text. An
                # unknown edit_hide flag for the archived edit_date is filled too.
                values: dict[str, Any] = {}
                if formatting is not None and message.text == new_text:
                    filled = self._fill_missing_formatting(message.raw_data, formatting)
                    if filled is not None:
                        values["raw_data"] = filled
                if self._fills_unknown_edit_hide(message, edit_date, edit_hide):
                    values["edit_hide"] = edit_hide
                if values:
                    await session.execute(
                        update(Message)
                        .where(and_(Message.chat_id == chat_id, Message.id == message_id))
                        .values(**values)
                    )
                    await session.commit()
                    logger.debug("Edit no-op text, unknown details filled")
                else:
                    logger.debug("Edit no-op: message already current")
                return "noop"

            await self._record_superseded_version(session, message, source)
            values = {"text": new_text, "edit_date": edit_date, "edit_hide": edit_hide}
            if formatting is not None:
                values["raw_data"] = _with_formatting_of(message.raw_data, formatting)
            await session.execute(
                update(Message).where(and_(Message.chat_id == chat_id, Message.id == message_id)).values(**values)
            )
            await session.commit()
            logger.debug("Updated archived message text")
            return "applied"

    @staticmethod
    def _fill_missing_formatting(raw_data: Any, formatting: dict[str, Any]) -> str | None:
        """``raw_data`` with the formatting keys it lacks added from ``formatting``; None when nothing is added.

        Rows archived before formatting was captured have no entities. A later
        event that is not an edit may fill them, and never replaces a key the
        archive already holds. ``raw_text`` comes with the entities it indexes.
        """
        raw = _parsed_raw_data(raw_data)
        if raw is None:
            return None
        raw = dict(raw)
        changed = False
        if "entities" not in raw and isinstance(formatting.get("entities"), list):
            raw["entities"] = formatting["entities"]
            if formatting.get("raw_text") is not None and "raw_text" not in raw:
                raw["raw_text"] = formatting["raw_text"]
            changed = True
        if formatting.get("rich_message") and "rich_message" not in raw:
            raw["rich_message"] = formatting["rich_message"]
            changed = True
        return json.dumps(raw) if changed else None

    async def get_unflagged_edit_ids(self, chat_id: int, id_range: tuple[int, int] | None = None) -> set[int]:
        """IDs of a chat's messages with ``edit_date`` set and no ``edit_hide`` flag.

        These rows were archived before migration 021 kept the flag. The sync
        pass fills the flag for them from the message it already fetched when
        the edit_date matches, so a reaction Telegram hid stops showing as an
        edit. The set shrinks to nothing as the flags are filled.

        ``id_range`` (lowest, highest), both inclusive, keeps only the ids of one
        slice: the rotating older-message pass reads a slice, not the chat.
        """
        async with self.db_manager.async_session_factory() as session:
            stmt = select(Message.id).where(
                and_(
                    Message.chat_id == chat_id,
                    Message.edit_date.isnot(None),
                    Message.edit_hide.is_(None),
                    or_(Message.is_deleted == 0, Message.is_deleted.is_(None)),
                )
            )
            if id_range is not None:
                stmt = stmt.where(Message.id.between(id_range[0], id_range[1]))
            result = await session.execute(stmt)
            return {row.id for row in result}

    async def get_edit_hide_backfill_rows(self, chat_id: int) -> list[tuple[int, datetime]]:
        """The work list of ``backfill-details`` for one chat: ``(message_id, edit_date)``.

        A row is listed when it has an ``edit_date``, no ``edit_hide`` and no
        kept version, and is not deleted. A kept version means a real edit the
        archive saw, whose pencil stays whatever the flag says; Telegram no
        longer serves a deleted message. One chat at a time, so the query is a
        range of the primary key and the list stays the size of one chat.
        Filling the flag takes a row off the list.
        """
        has_version = (
            select(MessageVersion.id)
            .where(
                and_(
                    MessageVersion.chat_id == Message.chat_id,
                    MessageVersion.message_id == Message.id,
                )
            )
            .exists()
        )
        stmt = (
            select(Message.id, Message.edit_date)
            .where(
                and_(
                    Message.chat_id == chat_id,
                    Message.edit_date.isnot(None),
                    Message.edit_hide.is_(None),
                    or_(Message.is_deleted == 0, Message.is_deleted.is_(None)),
                    ~has_version,
                )
            )
            .order_by(Message.id)
        )
        async with self.db_manager.async_session_factory() as session:
            result = await session.execute(stmt)
            return [(row.id, row.edit_date) for row in result]

    @retry_on_locked()
    async def fill_edit_hide(self, chat_id: int, message_id: int, edit_date: datetime, edit_hide: int) -> bool:
        """Fill an unknown ``edit_hide`` for the ``edit_date`` the archive holds.

        Writes only when the stored flag is NULL and the stored edit_date is
        this one, so it fills an unknown value beside the same date and
        overwrites nothing. Text, edit_date and versions are left alone.
        Returns True when a row changed.
        """
        edit_date = _strip_tz(edit_date)
        async with self.db_manager.async_session_factory() as session:
            result = await session.execute(
                update(Message)
                .where(
                    and_(
                        Message.chat_id == chat_id,
                        Message.id == message_id,
                        Message.edit_date == edit_date,
                        Message.edit_hide.is_(None),
                    )
                )
                .values(edit_hide=1 if edit_hide else 0)
            )
            await session.commit()
            return bool(result.rowcount)

    async def backfill_is_outgoing(self, owner_id: int) -> None:
        """Backfill is_outgoing flag for messages sent by the owner."""
        async with self.db_manager.async_session_factory() as session:
            result = await session.execute(
                update(Message)
                .where(
                    and_(Message.sender_id == owner_id, or_(Message.is_outgoing == 0, Message.is_outgoing.is_(None)))
                )
                .values(is_outgoing=1)
            )
            await session.commit()
            if result.rowcount > 0:
                logger.info(f"Backfilled is_outgoing=1 for {result.rowcount} messages from owner {owner_id}")

    def _message_to_dict(self, message: Message) -> dict[str, Any]:
        """Convert Message model to dictionary.

        v6.0.0: media_type, media_id, media_path removed - use media_items relationship.
        """
        is_deleted = getattr(message, "is_deleted", 0)
        if not isinstance(is_deleted, int):
            is_deleted = 0
        deleted_at = getattr(message, "deleted_at", None)
        if not isinstance(deleted_at, datetime):
            deleted_at = None
        sender_name = getattr(message, "sender_name", None)
        sender_name = sender_name.strip() if _is_nonblank_text(sender_name) else None
        edit_hide = getattr(message, "edit_hide", None)
        if not isinstance(edit_hide, int):
            edit_hide = None

        return {
            "id": message.id,
            "chat_id": message.chat_id,
            "sender_id": message.sender_id,
            "sender_name": sender_name,
            "date": message.date,
            "text": message.text,
            "reply_to_msg_id": message.reply_to_msg_id,
            "reply_to_top_id": message.reply_to_top_id,
            "reply_to_text": message.reply_to_text,
            "forward_from_id": message.forward_from_id,
            "edit_date": message.edit_date,
            "edit_hide": edit_hide,
            "raw_data": message.raw_data,
            "created_at": message.created_at,
            "is_outgoing": message.is_outgoing,
            "is_pinned": message.is_pinned,
            "is_deleted": int(is_deleted),
            "deleted_at": deleted_at,
            "ai_comment": message.ai_comment,
            "ocr_text": _visible_ocr_text(message.ocr_text),
        }

    def _message_version_to_dict(self, row: MessageVersion) -> dict[str, Any]:
        return {
            "chat_id": row.chat_id,
            "message_id": row.message_id,
            "text": row.text,
            "date": row.date,
        }

    def _message_version_detail_to_dict(self, row: MessageVersion) -> dict[str, Any]:
        """A version for the edit history: the export fields plus when and by which path it was
        captured and its own formatting (``entities``, ``rich_message``; None when unknown)."""
        entities = _json_or_none(row.entities)
        rich_message = _json_or_none(row.rich_message)
        return {
            **self._message_version_to_dict(row),
            "captured_at": row.captured_at,
            "source": row.source,
            "entities": entities if isinstance(entities, list) and entities else None,
            "rich_message": rich_message if isinstance(rich_message, dict) and rich_message else None,
        }

    async def get_message_versions(self, chat_id: int, message_id: int, limit: int = 100) -> list[dict[str, Any]]:
        """Get preserved previous versions for a message, newest first.

        A version whose media an edit replaced carries it as ``media``, a list
        of ``_media_version_to_dict`` rows: the media kept in ``media_versions``
        with the same ``date``, which is when that text and that media became
        current together. Earlier media with no text version of its date (the
        text version could not be written) is listed as its own version, with
        ``text`` None and ``media_only`` True, so no kept file goes unlisted.
        """
        async with self.db_manager.async_session_factory() as session:
            stmt = (
                select(MessageVersion)
                .where(and_(MessageVersion.chat_id == chat_id, MessageVersion.message_id == message_id))
                .order_by(MessageVersion.date.desc(), MessageVersion.id.desc())
                .limit(limit)
            )
            result = await session.execute(stmt)
            versions = [self._message_version_detail_to_dict(row) for row in result.scalars()]

            # Every earlier media of the message, in the order it was kept: its
            # position (1, 2, 3...) is the number get_media_version takes. A
            # message has a handful at most.
            media_stmt = (
                select(MediaVersion)
                .where(and_(MediaVersion.chat_id == chat_id, MediaVersion.message_id == message_id))
                .order_by(MediaVersion.id)
            )
            media_rows = (await session.execute(media_stmt)).scalars().all()

        if not media_rows:
            return versions
        numbers = {media_row.id: position for position, media_row in enumerate(media_rows, start=1)}
        media_rows = sorted(media_rows, key=lambda row: (row.date, row.id), reverse=True)[:limit]
        by_date: dict[datetime, dict[str, Any]] = {}
        for version in versions:
            by_date.setdefault(version["date"], version)
        for media_row in media_rows:
            media = self._media_version_to_dict(media_row)
            media["number"] = numbers[media_row.id]
            version = by_date.get(media_row.date)
            if version is None:
                version = {
                    "chat_id": media_row.chat_id,
                    "message_id": media_row.message_id,
                    "text": None,
                    "date": media_row.date,
                    "captured_at": media_row.captured_at,
                    "source": media_row.source,
                    "entities": None,
                    "rich_message": None,
                    "media_only": True,
                }
                by_date[media_row.date] = version
                versions.append(version)
            version.setdefault("media", []).append(media)
        versions.sort(key=lambda version: version["date"], reverse=True)
        return versions[:limit]

    @staticmethod
    def _media_version_to_dict(row: MediaVersion) -> dict[str, Any]:
        """An earlier media for the edit history. ``file_path`` is for the web
        layer, which turns it into a URL and never sends it."""
        return {
            "id": row.id,
            "type": row.type,
            "file_name": row.file_name,
            "file_path": row.file_path,
            "file_size": row.file_size,
            "mime_type": row.mime_type,
            "width": row.width,
            "height": row.height,
            "duration": row.duration,
            "downloaded": bool(row.downloaded),
            "skip_reason": row.skip_reason,
            "first_seen": row.first_seen,
            "date": row.date,
            "captured_at": row.captured_at,
            "source": row.source,
        }

    async def get_media_version(self, chat_id: int, message_id: int, number: int) -> dict[str, Any] | None:
        """One earlier media of one message in one chat, for a bytes route.

        ``number`` is the media's position among the message's earlier media in
        the order they were kept (1 for the first), as ``get_message_versions``
        numbers them, so a URL names no archive-wide id. Chat-bound in SQL:
        another chat or message finds nothing.
        """
        if number < 1:
            return None
        async with self.db_manager.async_session_factory() as session:
            row = (
                await session.execute(
                    select(MediaVersion)
                    .where(and_(MediaVersion.chat_id == chat_id, MediaVersion.message_id == message_id))
                    .order_by(MediaVersion.id)
                    .offset(number - 1)
                    .limit(1)
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            return {
                "id": row.media_id,
                "message_id": row.message_id,
                "chat_id": row.chat_id,
                "type": row.type,
                "file_path": row.file_path,
                "file_name": row.file_name,
                "file_size": row.file_size,
                "mime_type": row.mime_type,
                "downloaded": row.downloaded,
            }

    async def get_message_snapshots(self, chat_id: int, message_id: int) -> list[dict[str, Any]]:
        """Every later poll or link-preview state kept for one message, oldest first."""
        async with self.db_manager.async_session_factory() as session:
            result = await session.execute(
                select(MessageSnapshot)
                .where(and_(MessageSnapshot.chat_id == chat_id, MessageSnapshot.message_id == message_id))
                .order_by(MessageSnapshot.id.asc())
            )
            return [
                {
                    "kind": row.kind,
                    "payload": _parsed_raw_data(row.payload),
                    "observed_at": row.observed_at,
                    "source": row.source,
                }
                for row in result.scalars()
            ]

    async def _newest_snapshots_of_page(
        self, session, chat_id: int, message_ids: list[int]
    ) -> dict[int, dict[str, dict[str, Any]]]:
        """For a page of messages, the newest ``message_snapshots`` row of each kind and how many there are.

        Keyed by message id, then by kind. Two indexed reads whatever the number
        of rows: the counts and newest ids grouped, then those rows.
        """
        if not message_ids:
            return {}
        groups = (
            await session.execute(
                select(
                    MessageSnapshot.message_id,
                    MessageSnapshot.kind,
                    func.max(MessageSnapshot.id).label("newest_id"),
                    func.count(MessageSnapshot.id).label("row_count"),
                )
                .where(and_(MessageSnapshot.chat_id == chat_id, MessageSnapshot.message_id.in_(message_ids)))
                .group_by(MessageSnapshot.message_id, MessageSnapshot.kind)
            )
        ).all()
        if not groups:
            return {}
        rows_result = await session.execute(
            select(MessageSnapshot).where(MessageSnapshot.id.in_([group.newest_id for group in groups]))
        )
        by_id = {row.id: row for row in rows_result.scalars()}
        newest: dict[int, dict[str, dict[str, Any]]] = {}
        for group in groups:
            row = by_id.get(group.newest_id)
            payload = _parsed_raw_data(row.payload) if row is not None else None
            if not payload:
                continue
            newest.setdefault(group.message_id, {})[group.kind] = {
                "payload": payload,
                "observed_at": row.observed_at,
                "source": row.source,
                "count": int(group.row_count or 0),
            }
        return newest

    @staticmethod
    def _snapshots_for_row(msg: dict[str, Any], newest: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """A row's ``snapshots``: per kind the newest state, and whether it differs from the first capture."""
        raw = msg.get("raw_data") if isinstance(msg.get("raw_data"), dict) else {}
        snapshots = {}
        for kind, snapshot in newest.items():
            first = raw.get(SNAPSHOT_RAW_KEYS.get(kind, kind))
            snapshots[kind] = {
                **snapshot,
                "differs_from_first": not isinstance(first, dict)
                or _canonical_json(first) != _canonical_json(snapshot["payload"]),
            }
        return snapshots

    def _message_versions_query(
        self,
        chat_id: int | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ):
        # No join to messages: versions already carry (chat_id, message_id), and
        # referential integrity is owned by the explicit deletes in
        # delete_message / delete_chat_and_related_data.
        stmt = select(MessageVersion)

        conditions = []
        if chat_id is not None:
            conditions.append(MessageVersion.chat_id == chat_id)
        if start_date:
            conditions.append(MessageVersion.date >= start_date)
        if end_date:
            conditions.append(MessageVersion.date <= end_date)
        if conditions:
            stmt = stmt.where(and_(*conditions))

        return stmt.order_by(
            MessageVersion.chat_id.asc(),
            MessageVersion.message_id.asc(),
            MessageVersion.date.asc(),
            MessageVersion.id.asc(),
        )

    async def get_message_versions_by_date_range(
        self,
        chat_id: int | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Get previous message versions by version date/chat filter."""
        async with self.db_manager.async_session_factory() as session:
            result = await session.execute(self._message_versions_query(chat_id, start_date, end_date))
            return [self._message_version_to_dict(row) for row in result.scalars()]

    async def iter_message_versions_for_export(self, chat_id: int):
        """Stream a chat's message versions one by one (async generator).

        Mirrors get_messages_for_export so the export endpoint never
        materializes an entire edit history in memory.
        """
        async with self.db_manager.async_session_factory() as session:
            result = await session.stream(self._message_versions_query(chat_id))
            async for row in result.scalars():
                yield self._message_version_to_dict(row)

    async def get_messages_for_export(
        self,
        chat_id: int,
        include_media: bool = False,
        *,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
    ):
        """
        Get messages for export with user info.
        Returns an async generator for streaming.

        v6.0.0: Media info now comes from the media table via JOIN.

        Args:
            chat_id: Chat ID to export
            include_media: If True, include media info from media table
            date_from: inclusive lower bound on Message.date (naive, same
                contract as get_messages_paginated's date_from)
            date_to: inclusive upper bound on Message.date

        Yields:
            Message dictionaries with user info
        """
        async with self.db_manager.async_session_factory() as session:
            if include_media:
                stmt = (
                    select(
                        Message.id,
                        Message.date,
                        Message.text,
                        Message.is_outgoing,
                        Message.reply_to_msg_id,
                        Message.sender_name,
                        Media.type.label("media_type"),
                        Media.file_path.label("media_file_path"),
                        Media.skip_reason.label("media_skip_reason"),
                        User.first_name,
                        User.last_name,
                        User.username,
                    )
                    .outerjoin(User, Message.sender_id == User.id)
                    .outerjoin(Media, and_(Media.message_id == Message.id, Media.chat_id == Message.chat_id))
                    .where(Message.chat_id == chat_id)
                    .order_by(Message.date.asc())
                )
            else:
                stmt = (
                    select(
                        Message.id,
                        Message.date,
                        Message.text,
                        Message.is_outgoing,
                        Message.reply_to_msg_id,
                        Message.sender_name,
                        User.first_name,
                        User.last_name,
                        User.username,
                    )
                    .outerjoin(User, Message.sender_id == User.id)
                    .where(Message.chat_id == chat_id)
                    .order_by(Message.date.asc())
                )

            if date_from is not None:
                stmt = stmt.where(Message.date >= date_from)
            if date_to is not None:
                stmt = stmt.where(Message.date <= date_to)

            result = await session.stream(stmt)
            async for row in result:
                msg = {
                    "id": row.id,
                    "date": row.date.isoformat() if hasattr(row.date, 'isoformat') else row.date,
                    "sender": {
                        "name": row.sender_name
                        or f"{row.first_name or ''} {row.last_name or ''}".strip()
                        or row.username
                        or "Unknown",
                        "username": row.username,
                    },
                    "text": row.text,
                    "is_outgoing": bool(row.is_outgoing),
                    "reply_to": row.reply_to_msg_id,
                }
                if include_media:
                    msg["media_type"] = row.media_type
                    msg["media_path"] = row.media_file_path
                yield msg

    async def get_boundary_message_id(self, chat_id: int, direction: str = "first") -> int | None:
        """Return the oldest or newest message ID for a chat.

        Args:
            chat_id: Chat ID to query
            direction: 'first' for oldest, 'last' for newest

        Returns:
            Message ID or None if chat has no messages
        """
        order = Message.date.asc() if direction == "first" else Message.date.desc()
        async with self.db_manager.async_session_factory() as session:
            stmt = (
                select(Message.id)
                .where(Message.chat_id == chat_id)
                .order_by(order)
                .limit(1)
            )
            result = await session.execute(stmt)
            row = result.scalar_one_or_none()
            return row

    async def get_last_message_id(self, chat_id: int) -> int:
        """Get the last synced message ID for a chat."""
        async with self.db_manager.async_session_factory() as session:
            stmt = select(SyncStatus.last_message_id).where(SyncStatus.chat_id == chat_id)
            result = await session.execute(stmt)
            row = result.scalar_one_or_none()
            return row if row else 0

    async def get_all_last_message_ids(self) -> dict[int, int]:
        """Bulk-load {chat_id: last_message_id} for all synced chats."""
        async with self.db_manager.async_session_factory() as session:
            stmt = select(SyncStatus.chat_id, SyncStatus.last_message_id)
            result = await session.execute(stmt)
            return {row.chat_id: row.last_message_id for row in result}

    async def get_chat_stats(self, chat_id: int) -> dict[str, Any]:
        """Get statistics for a specific chat (message count, media count, total size).

        Returns:
            Dict with keys: messages, deleted_messages, edited_messages (``_edited_predicate``),
            media_files, total_size_bytes, first_message_date, last_message_date
        """
        async with self.db_manager.async_session_factory() as session:
            # Message count
            msg_result = await session.execute(select(func.count(Message.id)).where(Message.chat_id == chat_id))
            message_count = msg_result.scalar() or 0

            # Media count and total size
            media_result = await session.execute(
                select(func.count(Media.id), func.coalesce(func.sum(Media.file_size), 0)).where(
                    Media.chat_id == chat_id
                )
            )
            media_row = media_result.one()
            media_count = media_row[0] or 0
            total_size = media_row[1] or 0

            # First and last message dates
            date_result = await session.execute(
                select(func.min(Message.date), func.max(Message.date)).where(Message.chat_id == chat_id)
            )
            date_row = date_result.one()
            first_message = date_row[0]
            last_message = date_row[1]

            # Rows deleted in Telegram that the archive kept (the viewer's "Deleted messages" count)
            deleted_result = await session.execute(
                select(func.count(Message.id)).where(and_(Message.chat_id == chat_id, Message.is_deleted == 1))
            )
            deleted_count = deleted_result.scalar() or 0

            # Edited (_edited_predicate), counted in two cheap parts so the scan
            # needs no per-row lookup: the rows Telegram marks, plus the few
            # unmarked rows that have a kept version (read from the versions table).
            marked_result = await session.execute(
                select(func.count(Message.id)).where(
                    and_(Message.chat_id == chat_id, self._marked_edited_predicate())
                )
            )
            unmarked = (
                select(MessageVersion.message_id)
                .join(
                    Message,
                    and_(Message.chat_id == MessageVersion.chat_id, Message.id == MessageVersion.message_id),
                )
                .where(and_(MessageVersion.chat_id == chat_id, ~self._marked_edited_predicate()))
                .distinct()
            )
            unmarked_result = await session.execute(
                select(func.count()).select_from(unmarked.subquery("unmarked_edits"))
            )
            edited_count = int(marked_result.scalar() or 0) + int(unmarked_result.scalar() or 0)

            return {
                "chat_id": chat_id,
                "messages": int(message_count),
                "deleted_messages": int(deleted_count),
                "edited_messages": edited_count,
                "media_files": int(media_count),
                "total_size_bytes": int(total_size),
                "total_size_mb": round(total_size / (1024 * 1024), 2) if total_size else 0,
                "first_message_date": first_message.isoformat() if first_message else None,
                "last_message_date": last_message.isoformat() if last_message else None,
            }

    async def get_messages_sync_data(
        self,
        chat_id: int,
        since: datetime | None = None,
        *,
        before: datetime | None = None,
        below_id: int | None = None,
        limit: int | None = None,
    ) -> dict[int, str | None]:
        """Get message IDs and their edit dates for sync checking.

        ``since`` (naive UTC, like ``Message.date``) keeps only messages posted at
        or after it, highest id first (SYNC_DELETIONS_EDITS_DAYS). None returns
        every stored message.

        ``before`` is the other side of that window: only messages posted before
        it, highest id first, for the rotating full pass
        (SYNC_DELETIONS_EDITS_OLDER_PER_RUN). ``below_id`` resumes that pass under
        its cursor (ids strictly below it) and ``limit`` caps the slice to the
        run's remaining budget.
        """
        async with self.db_manager.async_session_factory() as session:
            # Exclude soft-deleted rows so sync doesn't re-check them. The is_(None) arm is
            # defensive (is_deleted is NOT NULL with server_default 0) and mirrors is_archived.
            stmt = select(Message.id, Message.edit_date).where(
                and_(Message.chat_id == chat_id, or_(Message.is_deleted == 0, Message.is_deleted.is_(None)))
            )
            if since is not None:
                stmt = stmt.where(Message.date >= since)
            if before is not None:
                stmt = stmt.where(Message.date < before)
            if below_id is not None:
                stmt = stmt.where(Message.id < below_id)
            # A filtered or capped read walks down from the newest id: a LIMIT
            # with no order would return an arbitrary slice.
            if since is not None or before is not None or below_id is not None or limit is not None:
                stmt = stmt.order_by(Message.id.desc())
            if limit is not None:
                stmt = stmt.limit(limit)
            result = await session.execute(stmt)
            return {row.id: row.edit_date for row in result}

    async def get_chat_id_for_message(self, message_id: int) -> int | None:
        """The one chat a peerless deletion can refer to, or None when unknown or ambiguous.

        Telegram sends deletions without a chat only for private chats and basic
        groups, which share one account-wide message id sequence; channel and
        supergroup deletions always name their channel. So channels (marked ids
        below -10**12) are never candidates, and when the same id exists in more
        than one remaining chat the deletion is skipped rather than guessed:
        tombstoning the wrong chat's message would be silent data loss.
        """
        async with self.db_manager.async_session_factory() as session:
            stmt = (
                select(Message.chat_id)
                .where(Message.id == message_id, Message.chat_id > -(10**12))
                .limit(2)
            )
            rows = (await session.execute(stmt)).all()
            return rows[0][0] if len(rows) == 1 else None

    async def get_migration_markers(self) -> list[tuple[int, int]]:
        """Return stored group→supergroup migration pointers (#228).

        Selects service messages whose ``raw_data.action_type`` is
        ``chat_migrate_to`` and returns ``(old_chat_id, new_marked_id)`` pairs,
        where ``new_marked_id`` is ``raw_data.migrate_to_id`` (already in marked
        ``-100…`` form, written by ``_process_message``). SELECT-only; used to
        reconcile scope for migrations that occurred while the archiver was
        offline (the dead basic group may no longer surface as a dialog).

        The ``LIKE`` clause is only a cheap prefilter — the authoritative match
        is the Python-side ``json.loads`` — so the result is portable across the
        SQLite and PostgreSQL backends without dialect-specific JSON operators.
        PII: ids are returned to the caller for scope reconciliation only.
        """
        markers: list[tuple[int, int]] = []
        async with self.db_manager.async_session_factory() as session:
            result = await session.execute(
                select(Message.chat_id, Message.raw_data).where(Message.raw_data.like('%"chat_migrate_to"%'))
            )
            for chat_id, raw in result.all():
                if not raw:
                    continue
                try:
                    data = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if data.get("action_type") != "chat_migrate_to":
                    continue
                new_id = data.get("migrate_to_id")
                if isinstance(new_id, int):
                    markers.append((chat_id, new_id))
        return markers
