"""Whether a media file on disk is whole, and whether the media disk is there at all.

Two questions every path that writes or judges a media file has to ask first.

A download can stop short. Telethon ends a single-stream download at the first
answer shorter than its request (an empty one included) and never compares the
total with the size Telegram declared, so a dropped connection used to leave a
truncated file that was recorded as downloaded. ``check_complete_download``
compares the landed file with the declared size (``declared_document_size``)
and refuses a short one: the file is removed and ``ShortDownloadError`` raised,
so the caller's retry and not-downloaded handling take over.

Files already kept short are found without decoding them: an MP4-family file
whose top-level boxes run past the end of the file, or that holds no index
(``moov``), at a size that is a multiple of Telethon's smallest request size
(``cut_short_state``). The stored ``file_size`` cannot tell, since it was read
from the short file itself.

A media volume that is not mounted, or a share that dropped, makes every stored
path read as missing. ``visible_media_root`` answers None then, and no row may
be changed or re-downloaded on that evidence: a download would land beside the
volume, and a failure would mark a file not downloaded that is not gone.

A media row can also name nothing: a chat-folder link into ``_shared`` whose
``_shared`` entry is gone (a broken link), or no chat entry at all (migration
013 moved legacy rows' paths between id-form folders without moving files).
``repair_media_row`` looks for a copy of the same media already on disk and
puts it back where the row points, never replacing anything that exists; with
no copy the row is marked not downloaded, keeping its path, so the next media
verification fetches it from Telegram. ``check_media`` runs that over every
row for the ``check-media`` command. Everything there is a few ``lstat`` calls
per row and a hash of each candidate; nothing walks the media tree.

Stdlib and the package's own stdlib-only helpers: the backup, the listener and
the maintenance scripts import it.
"""

from __future__ import annotations

import logging
import os
import re
import struct
from dataclasses import dataclass, field
from typing import Any

from .message_utils import (
    METADATA_ONLY_MEDIA_TYPES,
    broken_shared_link_target,
    compute_file_hash,
    normalize_media_path,
    place_copy,
    resolve_shared_file_path,
)
from .web.media_utils import CHANNEL_ID_OFFSET

logger = logging.getLogger(__name__)

# A video or audio file whose download stopped early (``cut_short_state``).
TRUNCATED = "truncated"  # no index, at a size a stopped download leaves: repairable
SUSPICIOUS = "suspicious"  # no index, at any other size: reported, never repaired

# The ISO base media formats whose top-level boxes ``iso_bmff_incomplete``
# walks. The extension decides, not the media type: a .mp4 sent as a file is a
# document and has the same risk. Matroska and Ogg are not checked.
ISO_BMFF_EXTENSIONS = frozenset({".mp4", ".m4v", ".m4a", ".mov", ".3gp"})

# Telethon's smallest request size for a file of known size
# (``utils.get_appropriated_part_size``: 128 KiB up to 100 MB, then 256 and
# 512 KiB). A download that stopped at a short answer ends on a multiple of its
# request size, so every such cut is a multiple of this.
CUT_SHORT_GRAIN = 128 * 1024


class ShortDownloadError(Exception):
    """A download wrote fewer bytes than the size Telegram declared for the file.

    The message carries sizes only, never a path.
    """


class ShortFileMismatchError(Exception):
    """The bytes of a file cut short are not the start of its complete download."""


def _photo_size_bytes(size: object) -> int:
    """Byte count of a Telethon ``PhotoSize`` variant, 0 when it carries none.

    ``PhotoSize`` has a scalar ``size``; ``PhotoSizeProgressive`` has only
    ``sizes``, whose largest entry is the full rendition. Cached and stripped
    sizes carry their bytes inline and count 0 here, so they never raise the
    declared size above what Telethon writes.
    """
    value = getattr(size, "size", None)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    progressive = getattr(size, "sizes", None)
    if isinstance(progressive, (list, tuple)):
        candidates = [v for v in progressive if isinstance(v, int) and not isinstance(v, bool)]
        if candidates:
            return max(candidates)
    return 0


def declared_document_size(message: object) -> int | None:
    """The exact byte count Telegram declares for a message's file, or None.

    ``document.size`` is a document's size. For a photo Telethon downloads the
    largest rendition, whose size is the largest ``_photo_size_bytes``. A photo
    with ``video_sizes`` is left out: Telethon sorts a video size above every
    photo size and may fetch the animated version instead, which would make a
    good file read as short. Only a real positive int counts, so test doubles
    (MagicMock attributes) never trigger the check.
    """
    media = getattr(message, "media", None)
    document = getattr(media, "document", None)
    size = getattr(document, "size", None)
    if isinstance(size, int) and not isinstance(size, bool) and size > 0:
        return size
    photo = getattr(media, "photo", None)
    sizes = getattr(photo, "sizes", None)
    if document is None and isinstance(sizes, (list, tuple)) and sizes:
        video_sizes = getattr(photo, "video_sizes", None)
        if video_sizes is None or (isinstance(video_sizes, (list, tuple)) and not video_sizes):
            largest = max(_photo_size_bytes(s) for s in sizes)
            if largest > 0:
                return largest
    return None


def check_complete_download(path: str | None, declared: int | None) -> None:
    """Remove the file at ``path`` and raise ``ShortDownloadError`` when it is shorter than ``declared``.

    A short download is never left on disk: a later run would take the file
    at its path as already downloaded. Nothing is checked without a declared
    size or without a file; a download that produced no file is handled where
    its path is collected.
    """
    if not declared or not path:
        return
    try:
        size = os.path.getsize(path)
    except OSError:
        return
    if size >= declared:
        return
    try:
        os.remove(path)
    except OSError:
        pass
    raise ShortDownloadError(f"download stopped at {size} of {declared} bytes")


def iso_bmff_incomplete(path: str) -> bool | None:
    """Whether an MP4-family file ends before its own boxes do.

    Walks the top-level boxes with seek and read, never reading a payload.
    True when a box's declared size (32-bit, or the 64-bit largesize when the
    size field is 1) runs past the end of the file, when the file ends inside a
    box header, or when the walk reaches the end with no ``moov`` box (the
    index a player needs). A size of 0 means "to the end of the file" and ends
    the walk. False when every box fits and a ``moov`` was seen. None when the
    file cannot be read, is empty, does not start with ``ftyp`` or holds a
    malformed box: such a file is not judged.
    """
    try:
        with open(path, "rb") as f:
            end = os.fstat(f.fileno()).st_size
            offset = 0
            seen_moov = False
            while offset < end:
                f.seek(offset)
                header = f.read(8)
                if len(header) < 8:
                    return None if offset == 0 else True
                size, kind = struct.unpack(">I4s", header)
                if offset == 0 and kind != b"ftyp":
                    return None
                header_len = 8
                if size == 1:
                    large = f.read(8)
                    if len(large) < 8:
                        return True
                    size = struct.unpack(">Q", large)[0]
                    header_len = 16
                if kind == b"moov":
                    seen_moov = True
                if size == 0:
                    break
                if size < header_len:
                    return None
                if offset + size > end:
                    return True
                offset += size
            if end == 0:
                return None
            return not seen_moov
    except OSError:
        return None


def cut_short_state(path: str | None) -> str | None:
    """TRUNCATED, SUSPICIOUS or None for the file at ``path``.

    Only an MP4-family extension (``ISO_BMFF_EXTENSIONS``) is looked at.
    TRUNCATED: ``iso_bmff_incomplete`` and a size that is a multiple of
    ``CUT_SHORT_GRAIN``, the shape a stopped Telethon download leaves.
    SUSPICIOUS: incomplete at any other size, which a stopped download does not
    explain, so it is reported and never repaired. None for everything else,
    a file that is not judged included.
    """
    if not path or os.path.splitext(path)[1].lower() not in ISO_BMFF_EXTENSIONS:
        return None
    if iso_bmff_incomplete(path) is not True:
        return None
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    return TRUNCATED if size % CUT_SHORT_GRAIN == 0 else SUSPICIOUS


def ensure_prefix_of(old_path: str, new_path: str, chunk_size: int = 1024 * 1024) -> None:
    """Raise ``ShortFileMismatchError`` unless ``old_path`` holds the first bytes of ``new_path``.

    The new file must be longer, and every byte of the old one must equal the
    byte at the same offset in the new one, so replacing the old file loses
    nothing the archive held.
    """
    if os.path.getsize(new_path) <= os.path.getsize(old_path):
        raise ShortFileMismatchError("the new download is not longer than the file it replaces")
    with open(old_path, "rb") as old, open(new_path, "rb") as new:
        while True:
            chunk = old.read(chunk_size)
            if not chunk:
                return
            if new.read(len(chunk)) != chunk:
                raise ShortFileMismatchError("the file cut short is not the start of the new download")


def visible_media_root(media_root: str | None) -> str | None:
    """The real path of the media root when the archive's disk is visibly there, else None.

    A missing, unreadable or empty media root means the process runs where the
    media volume is not mounted (a volume left out, a RAID that did not
    assemble, a share that dropped). Every stored path would then read as
    missing, so nothing may be re-downloaded or marked on that evidence.
    """
    if not media_root:
        return None
    try:
        if not os.path.isdir(media_root):
            return None
        with os.scandir(media_root) as entries:
            if next(entries, None) is None:
                return None
    except (OSError, TypeError, ValueError):
        return None
    return os.path.realpath(media_root)


SHARED_DIR_NAME = "_shared"

# Row states, as repair_media_row and inspect_media_row report them.
PRESENT = "present"  # the path resolves to a file
RESTORED = "restored"  # a copy was put back
RESTORABLE = "restorable"  # a copy exists (inspection only)
REFETCH = "refetch"  # no copy anywhere: marked not downloaded
MISSING = "missing"  # no copy anywhere (inspection only)
KEPT = "kept"  # an entry exists but cannot be read from here: left alone
# A location, contact, poll or other metadata-only kind: the row is the whole
# record and has no file. An old ``.bin`` path on one is a leftover, never a
# missing file.
PLACEHOLDER = "placeholder"

# A name that starts with a Telegram file id (a 64-bit number) names one
# Telegram file wherever it appears. The fallback name for media without a file
# id, ``<message_id>_<type>.<ext>``, names a different file in every chat.
_TELEGRAM_FILE_NAME = re.compile(r"^\d{12,}")


def resolve_stored_media_path(value: str | None, media_root: str | None) -> str | None:
    """A stored ``file_path`` as a path on this machine, or None.

    Relative and moved-root paths are anchored under the current media root
    (``normalize_media_path``); an absolute path that cannot be anchored is
    used as stored.
    """
    if not value:
        return None
    if media_root:
        relative = normalize_media_path(value, media_root)
        if relative:
            return os.path.join(media_root, *relative.split("/"))
    return value if os.path.isabs(value) else None


def chat_folder_alternates(folder: str) -> list[str]:
    """The other id forms of a chat's media folder: ``N``, ``-N`` and ``-100N``.

    Channels and supergroups were stored under the plain id before v4.0.5 and
    under ``-100N`` after it, and a group re-keyed between ``-N`` and ``-100N``
    keeps files under both. A name that is not a number has no alternates.
    """
    try:
        value = int(folder)
    except ValueError:
        return []
    raw = abs(value)
    if raw > CHANNEL_ID_OFFSET:
        raw -= CHANNEL_ID_OFFSET
    if raw == 0:
        return []
    forms = (str(raw), str(-raw), str(-(CHANNEL_ID_OFFSET + raw)))
    return [form for form in forms if form != folder]


@dataclass
class MediaInspection:
    """What one row's path holds, and where a copy of its file is."""

    state: str
    path: str | None = None
    # The path to create: the missing ``_shared`` entry of a broken link, or
    # the missing chat entry itself.
    restore_to: str | None = None
    broken_link: bool = False
    source: str | None = None
    candidates_checked: list[str] = field(default_factory=list)


def _matches(candidate: str, file_name: str | None, content_hash: str | None, file_size: int | None) -> bool:
    """Whether ``candidate`` is a copy of the row's file.

    A known content hash decides alone. Without one, the name has to carry a
    Telegram file id and the size has to match when the row knows it.
    """
    try:
        if not os.path.isfile(candidate):
            return False
        if content_hash:
            return compute_file_hash(candidate) == content_hash
        if not file_name or not _TELEGRAM_FILE_NAME.match(os.path.basename(file_name)):
            return False
        if file_size and file_size > 0:
            return os.path.getsize(candidate) == file_size
        return os.path.getsize(candidate) > 0
    except OSError:
        return False


def _local_candidates(media_root: str, path: str, file_name: str, content_hash: str | None) -> list[str]:
    """Paths that may hold a copy, cheapest first. None of them walks a tree."""
    shared_dir = os.path.join(media_root, SHARED_DIR_NAME)
    candidates: list[str] = []
    if content_hash:
        found = resolve_shared_file_path(shared_dir, file_name, content_hash)
        if found:
            candidates.append(found)
    found = resolve_shared_file_path(shared_dir, file_name, None)
    if found:
        candidates.append(found)
    folder = os.path.basename(os.path.dirname(path))
    parent = os.path.dirname(os.path.dirname(path))
    for alternate in chat_folder_alternates(folder):
        candidates.append(os.path.join(parent, alternate, os.path.basename(path)))
        if os.path.basename(path) != file_name:
            candidates.append(os.path.join(parent, alternate, file_name))
    return list(dict.fromkeys(candidates))


def inspect_media_row(
    row: dict[str, Any], media_root: str, extra_candidates: list[str] | tuple[str, ...] = ()
) -> MediaInspection:
    """Classify one media row and find a copy of its file. Writes nothing.

    ``extra_candidates`` are more paths to try, such as the paths of other rows
    with the same content hash.
    """
    if row.get("type") in METADATA_ONLY_MEDIA_TYPES:
        return MediaInspection(state=PLACEHOLDER)
    path = resolve_stored_media_path(row.get("file_path"), media_root)
    if not path:
        return MediaInspection(state=MISSING)
    if os.path.isfile(path):
        return MediaInspection(state=PRESENT, path=path)

    broken_link = False
    if os.path.lexists(path):
        restore_to = broken_shared_link_target(path, os.path.join(media_root, SHARED_DIR_NAME))
        if restore_to is None:
            # A link out of the archive, a _shared entry nobody here can
            # follow, or something that is not a file: the archive did not
            # make it and does not touch it.
            return MediaInspection(state=KEPT, path=path)
        broken_link = True
    else:
        restore_to = path

    file_name = row.get("file_name") or os.path.basename(path)
    content_hash = row.get("content_hash") or None
    candidates = _local_candidates(media_root, path, file_name, content_hash) + list(extra_candidates)
    checked: list[str] = []
    for candidate in dict.fromkeys(candidates):
        if not candidate or os.path.realpath(candidate) == os.path.realpath(restore_to):
            continue
        checked.append(candidate)
        if _matches(candidate, file_name, content_hash, row.get("file_size")):
            return MediaInspection(
                state=RESTORABLE,
                path=path,
                restore_to=restore_to,
                broken_link=broken_link,
                source=candidate,
                candidates_checked=checked,
            )
    return MediaInspection(
        state=MISSING, path=path, restore_to=restore_to, broken_link=broken_link, candidates_checked=checked
    )


def restore_from_copy(inspection: MediaInspection, media_root: str) -> bool:
    """Put the copy an inspection found where the row expects it.

    A broken link gets its ``_shared`` entry back and is itself left as it is.
    A missing chat entry becomes a symlink when the copy is in ``_shared`` (the
    shape the backup writes), and otherwise a hardlink or copy of the file.
    Returns False when the target cannot be written; True when it was written
    or appeared meanwhile holding a file.
    """
    if inspection.state != RESTORABLE or not inspection.source or not inspection.restore_to:
        return False
    target = inspection.restore_to
    shared_dir = os.path.realpath(os.path.join(media_root, SHARED_DIR_NAME))
    try:
        if not inspection.broken_link and os.path.realpath(inspection.source).startswith(shared_dir + os.sep):
            os.makedirs(os.path.dirname(target), exist_ok=True)
            os.symlink(os.path.relpath(inspection.source, os.path.dirname(target)), target)
        else:
            place_copy(inspection.source, target)
    except FileExistsError:
        return os.path.isfile(inspection.path or target)
    except OSError as e:
        # Type only: the path carries the chat-id folder.
        logger.warning(f"Could not restore a media file from its copy: {type(e).__name__}")
        return False
    return True


async def inspect_media_row_with_db(db: Any, row: dict[str, Any], media_root: str) -> MediaInspection:
    """``inspect_media_row``, also trying the paths of other rows with the same content hash."""
    inspection = inspect_media_row(row, media_root)
    content_hash = row.get("content_hash")
    if inspection.state != MISSING or not inspection.restore_to or not content_hash:
        return inspection
    try:
        stored = await db.get_media_paths_by_content_hash(content_hash)
    except Exception as e:
        logger.debug(f"Could not look up copies by content hash: {type(e).__name__}")
        return inspection
    twins = [path for value in stored if (path := resolve_stored_media_path(value, media_root))]
    if not twins:
        return inspection
    return inspect_media_row(row, media_root, extra_candidates=twins)


async def repair_media_row(db: Any, row: dict[str, Any], media_root: str, *, refetch: bool = True) -> str:
    """Make one row's path hold its file again, or hand it back to the download.

    Returns PRESENT, RESTORED, REFETCH, MISSING (``refetch`` off, or the mark
    failed), KEPT or PLACEHOLDER. A metadata-only row is never repaired or
    fetched. REFETCH marks the row not downloaded and keeps its path, which
    keeps it in the next media verification; that download fills a broken
    link's ``_shared`` entry under the name the link holds, so the link itself
    is never rewritten.
    """
    inspection = await inspect_media_row_with_db(db, row, media_root)
    if inspection.state in (PRESENT, KEPT, PLACEHOLDER):
        return inspection.state
    if inspection.state == RESTORABLE and restore_from_copy(inspection, media_root):
        return RESTORED
    if not refetch or row.get("id") is None:
        return MISSING
    try:
        await db.mark_media_for_redownload(row["id"], keep_path=True)
    except Exception as e:
        logger.warning(f"Could not mark media for re-download: {type(e).__name__}")
        return MISSING
    return REFETCH


def _empty_media_report() -> dict[str, int]:
    return dict.fromkeys(
        (
            "checked",
            "present",
            "broken_links",
            "missing_files",
            "restorable",
            "refetch",
            "refetch_failed",
            "restored",
            "restore_failed",
            "kept",
            "placeholders",
        ),
        0,
    )


async def check_media(db: Any, media_root: str, *, repair: bool = False, chat_id: int | None = None) -> dict[str, int]:
    """Check every downloaded media row, and repair with ``repair``.

    The ``check-media`` command. Rows are read in batches, each costing a few
    ``lstat`` calls; the media tree is never walked. Without ``repair`` nothing
    is written. Counts only: never ids, paths or names. Raises RuntimeError
    when the media folder is not visible here, since every row would read as
    missing.
    """
    if visible_media_root(media_root) is None:
        raise RuntimeError("the media folder is missing, unreadable or empty here")
    report = _empty_media_report()
    async for batch in db.iter_media_for_verification():
        for row in batch:
            if not row.get("downloaded"):
                continue
            if chat_id is not None and row.get("chat_id") != chat_id:
                continue
            report["checked"] += 1
            inspection = await inspect_media_row_with_db(db, row, media_root)
            if inspection.state == PRESENT:
                report["present"] += 1
                continue
            if inspection.state == KEPT:
                report["kept"] += 1
                continue
            if inspection.state == PLACEHOLDER:
                report["placeholders"] += 1
                continue
            report["broken_links" if inspection.broken_link else "missing_files"] += 1
            if inspection.state == RESTORABLE:
                report["restorable"] += 1
                if repair:
                    report["restored" if restore_from_copy(inspection, media_root) else "restore_failed"] += 1
                continue
            if not repair:
                report["refetch"] += 1
                continue
            try:
                await db.mark_media_for_redownload(row["id"], keep_path=True)
            except Exception as e:
                # One row's failure is counted and the check goes on.
                logger.warning(f"Could not mark media for re-download: {type(e).__name__}")
                report["refetch_failed"] += 1
            else:
                report["refetch"] += 1
    return report


def format_media_check(report: dict[str, int], *, repair: bool) -> list[str]:
    """The report as plain lines for a terminal."""
    if repair:
        head = "Media check and repair:"
    else:
        head = "Media check (dry run, nothing changed; run with --repair to fix):"
    lines = [
        head,
        f"  Rows checked:              {report['checked']}",
        f"  Files in place:            {report['present']}",
        f"  Broken links:              {report['broken_links']}  (a link into _shared whose file is gone)",
        f"  Missing files:             {report['missing_files']}  (nothing at the row's path)",
    ]
    if repair:
        lines += [
            f"  Restored from a copy:      {report['restored']}",
            f"  Marked to download again:  {report['refetch']}  "
            "(the next backup with VERIFY_MEDIA=true fetches them from Telegram)",
        ]
        if report["restore_failed"]:
            lines.append(f"  Could not restore:         {report['restore_failed']}  (see the log)")
        if report["refetch_failed"]:
            lines.append(f"  Could not mark:            {report['refetch_failed']}  (see the log)")
    else:
        lines += [
            f"  Copy found on disk:        {report['restorable']}  (--repair puts it back)",
            f"  No copy on disk:           {report['refetch']}  (--repair marks them to download again)",
        ]
    if report["kept"]:
        lines.append(f"  Left alone:                {report['kept']}  (an entry this process cannot read)")
    if report["placeholders"]:
        lines.append(
            f"  Placeholders:              {report['placeholders']}  "
            "(locations, contacts and polls have no file; an old .bin path on them is left as it is)"
        )
    return lines


__all__ = [
    "CUT_SHORT_GRAIN",
    "ISO_BMFF_EXTENSIONS",
    "KEPT",
    "MISSING",
    "PLACEHOLDER",
    "PRESENT",
    "REFETCH",
    "RESTORABLE",
    "RESTORED",
    "SUSPICIOUS",
    "TRUNCATED",
    "MediaInspection",
    "ShortDownloadError",
    "ShortFileMismatchError",
    "chat_folder_alternates",
    "check_complete_download",
    "check_media",
    "cut_short_state",
    "declared_document_size",
    "ensure_prefix_of",
    "format_media_check",
    "inspect_media_row",
    "inspect_media_row_with_db",
    "iso_bmff_incomplete",
    "repair_media_row",
    "resolve_stored_media_path",
    "restore_from_copy",
    "visible_media_root",
]
