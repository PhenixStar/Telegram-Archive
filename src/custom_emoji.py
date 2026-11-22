"""The files of custom (premium) emoji, fetched once per document id.

A reaction made with a custom emoji is stored as ``custom_<document_id>`` and a
custom emoji in text keeps its ``document_id`` in the message entities. A
pending ``custom_emoji`` row is added the first time an id is seen
(``reconcile_reactions`` for reactions, ``note_message_custom_emoji`` after a
message write); this module fetches the pending rows.

As the official apps do:

* one store keyed by document id, shared by every chat;
* only unknown ids are asked for, 100 per ``messages.getCustomEmojiDocuments``
  call (Telegram Desktop's ``kMaxPerRequest``);
* a file already stored is never written again, so no id is downloaded twice;
* an id the answer leaves out is asked again, at most
  ``CUSTOM_EMOJI_MAX_ATTEMPTS`` times.

The file goes to ``<media>/_emoji/<document_id>.<webp|tgs|webm>``: a picture,
a Lottie animation or a video, the same three kinds the fork stores stickers
as. A FloodWait longer than ``call_with_flood_retry`` sleeps out stops the
step for this run and leaves the rest pending, so it never stalls a backup.
Nothing is logged but counts and error type names.
"""

import asyncio
import logging
import os
from collections.abc import Iterable

from telethon.errors import FloodPremiumWaitError, FloodWaitError

from .db.adapter_media import (
    CUSTOM_EMOJI_DIR,
    custom_emoji_file_name,
    custom_emoji_ids_from_entities,
)
from .message_utils import finalize_atomic_download, utcnow_naive

logger = logging.getLogger(__name__)

# Ids per getCustomEmojiDocuments call.
CUSTOM_EMOJI_BATCH = 100
# Files per run.
CUSTOM_EMOJI_MAX_PER_RUN = 500
# Fetches that find nothing before a row gets its skip reason.
CUSTOM_EMOJI_MAX_ATTEMPTS = 3
# A custom emoji is a 100x100 sticker: tens of KB. The cap only stops a file that is not one.
CUSTOM_EMOJI_MAX_BYTES = 512 * 1024
CUSTOM_EMOJI_DOWNLOAD_TIMEOUT_SECONDS = 60
CUSTOM_EMOJI_PAUSE_SECONDS = 1.0
# Set once the ids stored before the custom_emoji table existed were collected.
CUSTOM_EMOJI_COLLECTED_KEY = "custom_emoji_collected"


def message_custom_emoji_ids(messages: Iterable[dict]) -> set[int]:
    """The custom emoji ids in the text entities of message rows about to be (or just) written."""
    ids: set[int] = set()
    for message in messages:
        raw = message.get("raw_data") if isinstance(message, dict) else None
        if isinstance(raw, dict):
            ids |= custom_emoji_ids_from_entities(raw.get("entities"))
    return ids


async def note_message_custom_emoji(db, messages: Iterable[dict]) -> None:
    """Give each new custom emoji in these messages' text a pending row; never raises.

    Called after the messages are written. A failure only delays the picture
    until the next run's collection or the next message carrying the id.
    """
    try:
        ids = message_custom_emoji_ids(messages)
        if ids:
            await db.note_custom_emoji(ids)
    except Exception as e:
        logger.warning(f"Could not note custom emoji ({type(e).__name__})")


async def note_entities_custom_emoji(db, entities: object) -> None:
    """``note_message_custom_emoji`` for one entity list (an edit's formatting); never raises."""
    await note_message_custom_emoji(db, [{"raw_data": {"entities": entities}}])


async def collect_stored_custom_emoji(db) -> int:
    """Once per archive: give every custom emoji stored before the table existed a pending row.

    Reads reactions, their history, message entities and their versions
    (``get_stored_custom_emoji_ids``), then marks the archive collected so
    later runs skip the full read. Returns how many ids were new.
    """
    if await db.get_metadata(CUSTOM_EMOJI_COLLECTED_KEY) == "1":
        return 0
    added = await db.note_custom_emoji(await db.get_stored_custom_emoji_ids())
    await db.set_metadata(CUSTOM_EMOJI_COLLECTED_KEY, "1")
    return added


def document_meta(doc: object) -> dict:
    """What a Document says about the emoji: mime type, size, width, height, alt and text colour."""
    meta: dict = {"mime_type": None, "size": None, "width": None, "height": None, "alt": None, "text_color": 0}
    mime_type = getattr(doc, "mime_type", None)
    if isinstance(mime_type, str):
        meta["mime_type"] = mime_type.lower()
    size = getattr(doc, "size", None)
    if isinstance(size, int) and not isinstance(size, bool):
        meta["size"] = size
    for attribute in getattr(doc, "attributes", None) or []:
        name = type(attribute).__name__
        if name in ("DocumentAttributeImageSize", "DocumentAttributeVideo"):
            width, height = getattr(attribute, "w", None), getattr(attribute, "h", None)
            if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
                meta["width"], meta["height"] = width, height
        elif name == "DocumentAttributeCustomEmoji":
            alt = getattr(attribute, "alt", None)
            if isinstance(alt, str) and alt:
                meta["alt"] = alt[:64]
            meta["text_color"] = 1 if getattr(attribute, "text_color", False) is True else 0
    return meta


def empty_counts() -> dict:
    return {
        "asked": 0,
        "saved": 0,
        "present": 0,
        "unavailable": 0,
        "unsupported": 0,
        "oversize": 0,
        "failed": 0,
        "deferred": 0,
        "flood_wait_seconds": 0,
    }


class _Flood(Exception):
    def __init__(self, seconds: int) -> None:
        super().__init__(seconds)
        self.seconds = seconds


def _complete_file(path: str, declared: int | None) -> bool:
    """True when ``path`` is a file with bytes in it, and at least ``declared`` of them when known."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return False
    return size > 0 and (not declared or size >= declared)


def _remove_leftovers(path: str, *candidates: str | None) -> None:
    for leftover in set(candidates):
        if leftover and leftover != path and os.path.exists(leftover):
            os.remove(leftover)


async def _download(client, call, doc: object, path: str, declared: int | None = None) -> str | None:
    """Download one document to ``path`` without ever replacing a file; the landed path or None.

    An empty download, or one shorter than ``declared`` (the Document's size),
    is unfinished: its temporary file goes and the attempt counts as failed,
    so the next run asks again instead of keeping a cut file for good.
    """
    task = asyncio.current_task()
    temporary = f"{path}.{os.getpid()}.{id(task) if task else 0}.part"
    try:
        result = await asyncio.wait_for(
            call(client.download_media, doc, file=temporary, call_timeout=None),
            timeout=CUSTOM_EMOJI_DOWNLOAD_TIMEOUT_SECONDS,
        )
    except (FloodWaitError, FloodPremiumWaitError) as e:
        _remove_leftovers(path, temporary)
        raise _Flood(int(getattr(e, "seconds", 0) or 0)) from None
    except BaseException:
        _remove_leftovers(path, temporary)
        raise
    actual = result if isinstance(result, str) else None
    produced = actual if (actual and os.path.exists(actual)) else temporary
    if os.path.exists(path):
        # Written meanwhile by another writer (the listener): the same file.
        # Ours goes, and theirs counts only when it is complete.
        _remove_leftovers(path, temporary, actual)
        return path if _complete_file(path, declared) else None
    if not _complete_file(produced, declared):
        _remove_leftovers(path, temporary, actual)
        return None
    return finalize_atomic_download(actual, temporary, path)


async def fetch_custom_emoji(
    client, db, media_root: str, *, call, limit: int = CUSTOM_EMOJI_MAX_PER_RUN, fresh_only: bool = False
) -> dict:
    """Fetch the files of up to ``limit`` pending custom emoji; counts, never raises.

    ``call`` is the flood-retry wrapper (``telegram_backup.call_with_flood_retry``).
    A FloodWait it does not sleep out stops the step for this run
    (``flood_wait_seconds``) and counts no attempt. ``fresh_only`` asks only
    for ids never tried: the listener's quick fetch leaves retries to the
    backup runs.
    """
    from telethon.tl.functions.messages import GetCustomEmojiDocumentsRequest

    counts = empty_counts()
    below = 1 if fresh_only else CUSTOM_EMOJI_MAX_ATTEMPTS
    try:
        pending = await db.get_pending_custom_emoji(limit, below)
        if not pending:
            return counts
        counts["deferred"] = max(0, await db.count_pending_custom_emoji(below) - len(pending))
        folder = os.path.join(media_root, CUSTOM_EMOJI_DIR)
        os.makedirs(folder, exist_ok=True)
        for start in range(0, len(pending), CUSTOM_EMOJI_BATCH):
            chunk = pending[start : start + CUSTOM_EMOJI_BATCH]
            if start:
                await asyncio.sleep(CUSTOM_EMOJI_PAUSE_SECONDS)
            counts["asked"] += len(chunk)
            try:
                documents = await call(client, GetCustomEmojiDocumentsRequest(document_id=chunk))
            except (FloodWaitError, FloodPremiumWaitError) as e:
                counts["asked"] -= len(chunk)
                counts["deferred"] += len(pending) - start
                counts["flood_wait_seconds"] = int(getattr(e, "seconds", 0) or 0) or 1
                break
            except Exception as e:
                logger.warning(f"Could not ask for custom emoji ({type(e).__name__})")
                for document_id in chunk:
                    if await db.count_custom_emoji_attempt(document_id, "failed", CUSTOM_EMOJI_MAX_ATTEMPTS):
                        counts["failed"] += 1
                continue
            answered = {getattr(doc, "id", None): doc for doc in documents or [] if type(doc).__name__ == "Document"}
            handled = 0
            try:
                for document_id in chunk:
                    doc = answered.get(document_id)
                    if doc is None:
                        if await db.count_custom_emoji_attempt(document_id, "unavailable", CUSTOM_EMOJI_MAX_ATTEMPTS):
                            counts["unavailable"] += 1
                    else:
                        await _store_one(client, call, db, folder, document_id, doc, counts)
                    handled += 1
            except _Flood as flood:
                # The id that met the FloodWait and every later one stay pending.
                counts["deferred"] += len(pending) - start - handled
                counts["flood_wait_seconds"] = flood.seconds or 1
                break
    except Exception as e:
        logger.warning(f"Custom emoji fetch stopped ({type(e).__name__}); the rest wait for the next run")
    return counts


async def _store_one(client, call, db, folder: str, document_id: int, doc: object, counts: dict) -> None:
    meta = document_meta(doc)
    known = {key: meta[key] for key in ("mime_type", "width", "height", "alt", "text_color")}
    file_name = custom_emoji_file_name(document_id, meta["mime_type"])
    if file_name is None:
        await db.update_custom_emoji(document_id, {**known, "skip_reason": "unsupported"})
        counts["unsupported"] += 1
        return
    if meta["size"] is not None and meta["size"] > CUSTOM_EMOJI_MAX_BYTES:
        await db.update_custom_emoji(document_id, {**known, "skip_reason": "oversize"})
        counts["oversize"] += 1
        return
    stored = {**known, "file_name": file_name, "downloaded": 1, "download_date": utcnow_naive()}
    path = os.path.join(folder, file_name)
    if os.path.isfile(path) and _complete_file(path, meta["size"]):
        # Kept by an earlier run: marked, never written again.
        await db.update_custom_emoji(document_id, stored)
        counts["present"] += 1
        return
    try:
        landed = await _download(client, call, doc, path, meta["size"])
    except _Flood:
        raise
    except Exception as e:  # a timeout, a network error, a full disk
        logger.warning(f"Could not download a custom emoji ({type(e).__name__})")
        landed = None
    if landed is None:
        await db.update_custom_emoji(document_id, known)
        if await db.count_custom_emoji_attempt(document_id, "failed", CUSTOM_EMOJI_MAX_ATTEMPTS):
            counts["failed"] += 1
        return
    await db.update_custom_emoji(document_id, stored)
    counts["saved"] += 1
