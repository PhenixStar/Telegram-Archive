"""Shared message processing utilities used by backup and listener modules."""

import asyncio
import errno
import hashlib
import logging
import os
import re
import shutil
import stat
import uuid
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# A drive-qualified Windows path: "C:/x", "C:\\x" or the drive-relative "C:x".
# Rows are never written by a Windows install in this deployment, but the
# normalizer below is lexical and cheap, so it stays general rather than
# assuming the two stale-root shapes seen once in production are the only
# ones a moved/renamed archive can ever produce.
_WINDOWS_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")


def normalize_media_path(file_path: str | None, media_root: str | Path | None) -> str | None:
    """Normalize a stored media path to a path relative to the CURRENT media root.

    Media rows store whatever the machine/moment that wrote them used:

    - a well-formed relative path (the healthy, common case);
    - an absolute path under the current media root (older rows, pre-refactor);
    - an absolute OR ``./``-prefixed relative path under a DIFFERENT root — the
      archive was moved to another directory, or a stale root was left behind
      by a past migration (production has both: 17.9k rows under an old
      ``/home/dgx/...`` mount and 930 rows stored as ``./data/backups/...``).

    The media directory is always named after the configured root's own last
    path component (``Config.media_path`` builds it as ``<BACKUP_PATH>/media``),
    so whatever follows that component in the stored path is the tail the
    current root expects, and a moved/renamed archive keeps working without
    rewriting a single row in the database.

    Deliberately lexical: no filesystem call. This runs for every media row of
    every gallery/message page, and the media root can be a network or FUSE
    mount on some installs, where a single ``Path.resolve()`` easily costs
    orders of magnitude more than a string compare. Nothing here is a security
    boundary — containment is enforced separately, where the bytes are
    actually read (the media-serving routes and the thumbnail generator both
    resolve the joined path and re-check it against the root).

    Returns the root-relative POSIX path (e.g. ``"126/file.jpg"``), or None
    when the row is empty or the path cannot be anchored to a known root at
    all (in which case the caller must treat the row as unresolvable, exactly
    as an absolute path with no matching root always has been).
    """
    if not file_path:
        return None

    # A stored file NAME never contains a backslash (sanitize_media_filename
    # collapses one before writing), so any backslash here is a directory
    # separator, whichever platform wrote the row.
    path = file_path.replace("\\", "/")
    if path.startswith("./"):
        path = path[2:]

    is_absolute = path.startswith("/") or bool(_WINDOWS_DRIVE_PREFIX.match(path))

    root = Path(media_root) if media_root else None
    if root is not None:
        root_posix = root.as_posix()
        root_name = root.name
        if is_absolute and path.startswith(root_posix + "/"):
            path = path[len(root_posix) + 1 :]
        elif root_name:
            # Anchor on the LAST occurrence of "/<media dir name>/": a moved
            # archive's old root can itself contain arbitrarily many path
            # segments, but the tail after its own media/ directory is what
            # the current root expects.
            anchor = "/" + root_name + "/"
            cut = path.rfind(anchor)
            if cut >= 0:
                path = path[cut + len(anchor) :]
            elif is_absolute:
                # Absolute and no trace of a media directory: cannot anchor.
                return None
        elif is_absolute:
            return None
    elif is_absolute:
        # No media root configured: an absolute row can't be verified at all.
        return None

    if not path or path.startswith("/") or ".." in path.split("/"):
        return None
    return path


def utcnow_naive() -> datetime:
    """Return current UTC time without tzinfo, for naive DB datetime columns."""
    return datetime.now(UTC).replace(tzinfo=None)


def account_deleted(entity: object | None) -> bool:
    """Whether Telegram reports this entity as a deleted account (``User.deleted``).

    Compared with ``is True`` so only a real Telethon flag counts: a chat or a
    channel has no such attribute, and a test double's auto-attribute is not True.
    """
    return getattr(entity, "deleted", None) is True


def sender_display_name(sender: object | None) -> str | None:
    """Return a trimmed capture-time display name for a Telegram sender.

    Used to snapshot ``Message.sender_name`` at capture time, so the viewer
    shows who sent a message as of capture rather than a User row's current
    (possibly since-changed) name. Prefers first/last name (users), falls
    back to title (chats/channels acting as sender) or username.
    """
    if sender is None:
        return None

    first_name = getattr(sender, "first_name", None)
    last_name = getattr(sender, "last_name", None)
    name_parts = [value.strip() for value in (first_name, last_name) if isinstance(value, str) and value.strip()]
    if name_parts:
        return " ".join(name_parts)

    for attribute in ("title", "username"):
        value = getattr(sender, attribute, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def compute_directory_size(path: str) -> int:
    """Return total on-disk size (bytes) of regular files under `path`.

    Walks the tree without following symlinks, summing each regular file's
    lstat size. Symlinks (used by the dedup _shared store) are not followed,
    so shared blobs are counted exactly once. Missing path or per-entry errors
    are ignored (best-effort, never raises)."""
    if not path or not os.path.isdir(path):
        return 0

    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            full = os.path.join(root, name)
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                continue
            total += st.st_size
    return total


def get_shared_file_path(shared_dir: str, file_name: str, content_hash: str | None) -> str:
    """Build the sharded path for a file in the shared store.

    Uses the first 2 hex characters of the content_hash as a subdirectory
    (256 buckets). Falls back to flat layout when no hash is available.
    """
    file_name = os.path.basename(file_name)
    if content_hash and len(content_hash) >= 2:
        bucket = content_hash[:2]
        return os.path.join(shared_dir, bucket, file_name)
    return os.path.join(shared_dir, file_name)


def resolve_shared_file_path(shared_dir: str, file_name: str, content_hash: str | None) -> str | None:
    """Find an existing file in the shared store, checking sharded then flat.

    Returns the path if found (via lexists, so symlinks count), else None.
    """
    file_name = os.path.basename(file_name)
    # Check sharded location first
    if content_hash and len(content_hash) >= 2:
        sharded = os.path.join(shared_dir, content_hash[:2], file_name)
        if os.path.lexists(sharded):
            return sharded
    else:
        # Hash unknown — scan shard buckets for the file
        try:
            for entry in os.scandir(shared_dir):
                if entry.is_dir() and len(entry.name) == 2:
                    candidate = os.path.join(entry.path, file_name)
                    if os.path.lexists(candidate):
                        return candidate
        except OSError:
            pass
    # Fallback: flat layout (pre-sharding installs)
    flat = os.path.join(shared_dir, file_name)
    if os.path.lexists(flat):
        return flat
    return None


def shared_link_target(path: str, shared_dir: str) -> str | None:
    """The ``_shared`` path a chat-folder symlink names, or None.

    None when ``path`` is not a symlink, or when the name it holds lies outside
    ``shared_dir``. Only the link's own text is read: the target does not have
    to exist. A link into some other store (git-annex keeps its objects under
    ``.git/annex``) is not ours, and None keeps every caller away from it.
    """
    try:
        target = os.readlink(path)
    except OSError:
        return None
    if not os.path.isabs(target):
        target = os.path.join(os.path.dirname(path), target)
    target = os.path.normpath(target)
    try:
        parent = os.path.realpath(os.path.dirname(target))
        root = os.path.realpath(shared_dir)
    except OSError:
        return None
    if parent != root and not parent.startswith(root + os.sep):
        return None
    return os.path.join(parent, os.path.basename(target))


def broken_shared_link_target(path: str, shared_dir: str) -> str | None:
    """The missing ``_shared`` entry behind a broken chat-folder link, or None.

    A link is broken in this sense only when the ``_shared`` entry it names is
    gone. An entry that is present but cannot be followed from here (a
    git-annex pointer whose object is not mounted, #143) is not broken: it is
    trusted and left alone, as it always was.
    """
    target = shared_link_target(path, shared_dir)
    if target is None or os.path.lexists(target):
        return None
    return target


def place_copy(source: str, dest: str) -> None:
    """Make ``dest`` hold the bytes of ``source``, never replacing an entry.

    A hardlink when the filesystem allows one: no space is used and both names
    keep the bytes, so neither can lose them while the other exists. Otherwise
    a copy under a private ``.part`` name, renamed into place. Raises
    FileExistsError when ``dest`` already exists, and OSError when neither way
    works.
    """
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    real = os.path.realpath(source)
    try:
        os.link(real, dest)
        return
    except FileExistsError:
        raise
    except OSError:
        pass  # another device, or a filesystem without hardlinks
    tmp = f"{dest}.{uuid.uuid4().hex}.part"
    try:
        shutil.copy2(real, tmp)
        if os.path.lexists(dest):
            raise FileExistsError(errno.EEXIST, "destination exists")
        os.replace(tmp, dest)
    finally:
        if os.path.lexists(tmp):
            os.remove(tmp)


def _link_chat_entry(
    shared_file_path: str,
    chat_media_dir: str,
    file_path: str,
    missing_target: str | None,
    logger: logging.Logger,
) -> None:
    """Point the chat-folder entry at a published ``_shared`` blob.

    With ``missing_target`` set, the chat entry is a link whose ``_shared``
    entry is gone: the blob is placed under that name and the link is left as
    it is. Otherwise a relative symlink is created; an entry another task
    created first is kept.

    The blob is never moved out of ``_shared``: it is published under its final
    name before this runs, so another chat may already link to it, and moving
    it would leave every other link pointing at nothing. Without symlinks the
    chat folder gets a copy.
    """
    if missing_target is not None:
        if os.path.realpath(missing_target) != os.path.realpath(shared_file_path):
            try:
                place_copy(shared_file_path, missing_target)
            except FileExistsError:
                pass  # another task restored it first
        logger.debug("Restored the shared file behind a broken media link")
        return
    try:
        rel_path = os.path.relpath(shared_file_path, chat_media_dir)
        try:
            os.symlink(rel_path, file_path)
        except FileExistsError:
            # Another concurrent task already created this entry: benign
            pass
        logger.debug("Created symlink for deduplicated media")
    except OSError as e:
        # Type only: OSError embeds the offending path, and media paths carry
        # the chat-id folder.
        logger.warning(f"Symlink not supported, copying shared file: {type(e).__name__}")
        shutil.copy2(shared_file_path, file_path)


async def deduplicate_shared_file(
    db: object,
    shared_file_path: str,
    shared_dir: str,
) -> tuple[str, str | None, bool]:
    """Check if newly downloaded content already exists in the shared store.

    Computes a SHA-256 hash, queries the DB for a match, and if found,
    removes the duplicate file and returns the path to the existing one.

    Returns (resolved_path, content_hash, reused_existing). The third
    element is True when the path points to a pre-existing canonical blob
    that must NOT be moved/deleted by the caller.
    """
    content_hash = compute_file_hash(shared_file_path)
    if not content_hash:
        return shared_file_path, content_hash, False

    existing = await db.find_media_by_content_hash(content_hash)
    if not existing or not existing.get("file_name"):
        return shared_file_path, content_hash, False

    existing_hash = existing.get("content_hash", "")
    existing_shared = resolve_shared_file_path(shared_dir, existing["file_name"], existing_hash)
    if not existing_shared:
        return shared_file_path, content_hash, False

    # Path traversal guard: resolved path must stay within shared_dir
    real_shared_dir = os.path.realpath(shared_dir)
    real_existing = os.path.realpath(existing_shared)
    if not (real_existing == real_shared_dir or real_existing.startswith(real_shared_dir + os.sep)):
        return shared_file_path, content_hash, False

    if not os.path.exists(existing_shared) or existing_shared == shared_file_path:
        return shared_file_path, content_hash, False

    # TOCTOU-safe removal: another process may have already cleaned up
    try:
        os.remove(shared_file_path)
    except FileNotFoundError:
        pass

    logger.debug(f"Content-hash dedup: {os.path.basename(shared_file_path)} matches existing {existing['file_name']}")
    return existing_shared, content_hash, True


def compute_file_hash(filepath: str, chunk_size: int = 65536) -> str | None:
    """Compute SHA-256 hex digest of a file, following symlinks."""
    try:
        h = hashlib.sha256()
        with open(filepath, "rb") as f:
            for chunk in iter(lambda: f.read(chunk_size), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def sanitize_media_filename(name: str) -> str:
    """Strip path components from an attacker-controlled media filename.

    Telegram document ``file_name`` attributes are remote-controlled and may
    contain ``/``, ``\\``, or ``..`` segments. Left unchecked these survive into
    ``media.file_name`` and later into on-disk ``os.replace`` targets, allowing a
    write outside the media store (#175 repair pass made this reachable). Collapse
    to a bare basename and neutralise residual traversal/separators.
    """
    name = name.replace("\\", "/")
    name = os.path.basename(name)
    name = name.replace("\x00", "")
    if name in ("", ".", ".."):
        return "_"
    return name


def finalize_atomic_download(actual_path: str | None, temporary_path: str, fallback_path: str) -> str | None:
    """Move a finished download to its intended filename.

    The temp path carries a unique ``.{pid}.{task}.part`` suffix so concurrent
    downloads never collide. Telethon's ``_get_proper_filename`` treats that
    trailing ``.part`` as the file extension and returns the temp path verbatim,
    so the produced file is always one of ``actual_path`` / ``temporary_path``.
    We rename it to the caller-provided ``fallback_path`` (the intended clean
    name, already carrying the correct extension), instead of deriving a name
    from the temp path — stripping only ``.part`` left names like
    ``video.mp4.7.140234567890`` on disk. See issue #175.
    """
    source = actual_path if (actual_path and os.path.exists(actual_path)) else None
    if source is None and os.path.exists(temporary_path):
        source = temporary_path
    if source is None:
        return None

    if source != fallback_path:
        os.replace(source, fallback_path)

    # Clean up a stale temp artifact if Telethon wrote the real file elsewhere.
    if temporary_path not in (fallback_path, source) and os.path.exists(temporary_path):
        try:
            os.remove(temporary_path)
        except OSError:
            pass

    return fallback_path if os.path.exists(fallback_path) else None


async def download_and_shard_media(
    db,
    download_coro,
    shared_dir: str,
    chat_media_dir: str,
    file_name: str,
    file_path: str,
    logger: logging.Logger,
) -> tuple[str | None, str | None]:
    """Download media to sharded shared store, create symlink in chat dir.

    Args:
        db: Database adapter (for deduplicate_shared_file)
        download_coro: Async callable that takes a tmp_path and returns actual path
        shared_dir: Path to _shared/ directory
        chat_media_dir: Chat's media directory (for relative symlinks)
        file_name: Media filename
        file_path: Full path where chat-dir symlink should be created
        logger: Logger instance

    Returns:
        (shared_file_path, content_hash) or (None, None) on failure
    """
    # Resolve existing file in shared store (sharded or flat fallback)
    shared_file_path = resolve_shared_file_path(shared_dir, file_name, None)

    # A chat link whose _shared entry is gone holds nothing. It is not trusted
    # like a live entry: the bytes are brought back under the name the link
    # already holds, so the link itself is never rewritten.
    missing_target = broken_shared_link_target(file_path, shared_dir)

    if os.path.lexists(file_path) and missing_target is None:
        # Chat symlink already exists — resolve hash if possible
        content_hash = None
        if shared_file_path and os.path.exists(shared_file_path):
            content_hash = compute_file_hash(shared_file_path)
        return shared_file_path, content_hash

    if shared_file_path and (missing_target is None or os.path.isfile(shared_file_path)):
        # File exists in shared — create symlink. Hash only when target resolves.
        content_hash = compute_file_hash(shared_file_path) if os.path.exists(shared_file_path) else None
        _link_chat_entry(shared_file_path, chat_media_dir, file_path, missing_target, logger)
        return shared_file_path, content_hash

    # First time seeing this file — download to unique .part then shard
    task_id = id(asyncio.current_task()) if asyncio.current_task() else 0
    tmp_shared_file_path = os.path.join(shared_dir, f"{file_name}.{os.getpid()}.{task_id}.part")
    if os.path.exists(tmp_shared_file_path):
        os.remove(tmp_shared_file_path)

    actual_path = await download_coro(tmp_shared_file_path)
    tmp_shared_file_path = finalize_atomic_download(
        actual_path if isinstance(actual_path, str) else None,
        tmp_shared_file_path,
        os.path.join(shared_dir, file_name),
    )
    if not tmp_shared_file_path or not os.path.exists(tmp_shared_file_path):
        logger.warning("Media download did not produce a file")
        return None, None
    logger.debug(f"Downloaded media to shared: {file_name}")

    # Content-hash dedup: check if identical content already exists
    tmp_shared_file_path, content_hash, reused = await deduplicate_shared_file(db, tmp_shared_file_path, shared_dir)

    # Move to sharded location if we own this file (not reused)
    if not reused and content_hash:
        actual_name = os.path.basename(tmp_shared_file_path)
        final_shared = get_shared_file_path(shared_dir, actual_name, content_hash)
        os.makedirs(os.path.dirname(final_shared), exist_ok=True)
        if tmp_shared_file_path != final_shared:
            os.replace(tmp_shared_file_path, final_shared)
        shared_file_path = final_shared
    else:
        shared_file_path = tmp_shared_file_path

    _link_chat_entry(shared_file_path, chat_media_dir, file_path, missing_target, logger)
    return shared_file_path, content_hash


def extract_webpage_preview(message: object) -> dict | None:
    """Extract a link-preview payload from a message's WebPage media (#323).

    Telegram resolves link previews server-side and attaches the result to
    the message as ``MessageMediaWebPage``; reading title/site_name/
    description back off it costs nothing, unlike a photo/video attachment.
    The preview's own photo is a Telegram-hosted ``Photo`` object, not a
    fetchable URL, and downloading webpage-preview media is out of scope for
    this port (see the port triage's #403 note: it needs this writer first),
    so the returned dict never carries a ``photo`` key.

    Returns None when the message has no webpage media, when Telegram is
    still resolving or failed to resolve it (``WebPagePending``/
    ``WebPageEmpty``), when there's nothing worth showing (no title and no
    site name), or when the URL isn't http(s) — the viewer opens `.url` in a
    new tab, so a `tg://`-or-other custom scheme here must not be treated as
    clickable.
    """
    # Imported here rather than at module scope: this module also ships in the
    # viewer image, whose Dockerfile states it is stdlib-only so the
    # internet-facing container need not carry telethon. Only the capture side
    # calls this function, so the import stays out of the viewer's path.
    from telethon.tl.types import MessageMediaWebPage, WebPage

    media = getattr(message, "media", None)
    if not isinstance(media, MessageMediaWebPage):
        return None
    webpage = media.webpage
    if not isinstance(webpage, WebPage):
        return None

    url = webpage.url
    if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
        return None

    title = webpage.title
    site_name = webpage.site_name
    if not title and not site_name:
        return None

    preview: dict[str, str] = {"url": url}
    if site_name:
        preview["site_name"] = site_name
    if title:
        preview["title"] = title
    if webpage.description:
        preview["description"] = webpage.description
    return preview


# Media types that are Telegram message payloads rather than downloadable
# files. THE single source for that split: the media pipeline stores them as
# metadata-only rows, the retry drain and the operator-status pending count
# must never treat them as failed downloads.
METADATA_ONLY_MEDIA_TYPES = frozenset(
    {
        "contact",
        "geo",
        "poll",
        "venue",
        "dice",
        "invoice",
        "story",
        "giveaway",
        "giveaway_results",
        "geo_live",
        "game",
        "unsupported",
    }
)

# The nine kinds official apps render as typed placeholders and the archive
# used to flatten to nothing (type=None, no record, no chip). Name-based so a
# bare MagicMock (type name "MagicMock") stays inert, matching the module's
# service_action_type idiom. GeoLive must precede Geo checks at call sites —
# handled here by exact class-name match, which cannot collide.
_EXTENDED_MEDIA_TYPES = {
    "MessageMediaGeo": "geo",
    "MessageMediaContact": "contact",
    "MessageMediaVenue": "venue",
    "MessageMediaDice": "dice",
    "MessageMediaInvoice": "invoice",
    "MessageMediaStory": "story",
    "MessageMediaGiveaway": "giveaway",
    "MessageMediaGiveawayResults": "giveaway_results",
    "MessageMediaGeoLive": "geo_live",
    "MessageMediaGame": "game",
    "MessageMediaUnsupported": "unsupported",
}


def classify_extended_media(media: object) -> str | None:
    """The metadata-only kinds whose payload the capture stores in raw_data.

    Nine of them are kinds _get_media_type's isinstance ladder misses. ``geo``
    and ``contact`` it does name (as bare media-row labels), but the row alone
    kept no coordinates, name or number, so the payload is stored here too.
    """
    if media is None:
        return None
    return _EXTENDED_MEDIA_TYPES.get(type(media).__name__)


def extract_extended_media_details(media: object, seen_at: datetime | None = None) -> tuple[str, dict] | None:
    """(raw_data key, salient fields) for an extended media kind, else None.

    Both writers store the payload under ``raw_data[key]`` so the viewer can
    render the card or chip official apps show. Field access is defensive
    (getattr chains) — a Telethon layer change degrades a card to its bare
    label, never fails a capture. Nothing here is logged (PII rule).

    ``seen_at`` is when the read saw the message (``message_seen_at``): a live
    location keeps it as ``at``, the time of the position it shows, because
    Telegram moves a live location by hidden edits.
    """
    kind = classify_extended_media(media)
    if kind is None:
        return None
    details: dict = {}
    try:
        if kind == "dice":
            details = {"emoticon": getattr(media, "emoticon", None), "value": getattr(media, "value", None)}
        elif kind == "venue":
            geo = getattr(media, "geo", None)
            details = {
                "title": getattr(media, "title", None),
                "address": getattr(media, "address", None),
                "provider": getattr(media, "provider", None),
                "venue_id": getattr(media, "venue_id", None),
                "venue_type": getattr(media, "venue_type", None),
                "lat": getattr(geo, "lat", None),
                "long": getattr(geo, "long", None),
                "accuracy_radius": getattr(geo, "accuracy_radius", None),
            }
        elif kind == "invoice":
            details = {
                "title": getattr(media, "title", None),
                "description": getattr(media, "description", None),
                "currency": getattr(media, "currency", None),
                "total_amount": getattr(media, "total_amount", None),
                "test": bool(getattr(media, "test", False)),
            }
        elif kind == "story":
            peer = getattr(media, "peer", None)
            peer_id = None
            if peer is not None:
                from telethon.utils import get_peer_id

                try:
                    peer_id = get_peer_id(peer)
                except Exception:
                    peer_id = None
            details = {"peer_id": peer_id, "story_id": getattr(media, "id", None)}
        elif kind == "giveaway":
            channels = getattr(media, "channels", None)
            until = getattr(media, "until_date", None)
            details = {
                "quantity": getattr(media, "quantity", None),
                "months": getattr(media, "months", None),
                "until_date": until.isoformat() if hasattr(until, "isoformat") else None,
                "channel_count": len(channels) if isinstance(channels, (list, tuple)) else None,
            }
        elif kind == "giveaway_results":
            details = {
                "winners_count": getattr(media, "winners_count", None),
                "months": getattr(media, "months", None),
            }
        elif kind == "geo":
            geo = getattr(media, "geo", None)
            details = {
                "lat": getattr(geo, "lat", None),
                "long": getattr(geo, "long", None),
                "accuracy_radius": getattr(geo, "accuracy_radius", None),
            }
        elif kind == "contact":
            details = {
                "first_name": getattr(media, "first_name", None),
                "last_name": getattr(media, "last_name", None),
                "phone_number": getattr(media, "phone_number", None),
                "vcard": getattr(media, "vcard", None),
                "user_id": getattr(media, "user_id", None),
            }
        elif kind == "geo_live":
            geo = getattr(media, "geo", None)
            details = {
                "lat": getattr(geo, "lat", None),
                "long": getattr(geo, "long", None),
                "period": getattr(media, "period", None),
                "heading": getattr(media, "heading", None),
                "accuracy_radius": getattr(geo, "accuracy_radius", None),
            }
            if isinstance(seen_at, datetime):
                if seen_at.tzinfo is not None:
                    seen_at = seen_at.astimezone(UTC).replace(tzinfo=None)
                details["at"] = seen_at.isoformat()
        elif kind == "game":
            game = getattr(media, "game", None)
            details = {
                "title": getattr(game, "title", None),
                "short_name": getattr(game, "short_name", None),
                "description": getattr(game, "description", None),
            }
        # "unsupported": presence alone is the signal; empty payload.
    except Exception:
        details = {}
    clean = {key: value for key, value in details.items() if isinstance(value, (str, int, float, bool))}
    if kind in ("geo", "geo_live", "venue") and not payload_has_point(clean):
        # GeoPointEmpty: a location Telegram no longer resolves. A lone
        # accuracy radius is no position, so the payload says "unavailable".
        clean.pop("accuracy_radius", None)
    return kind, clean


def _is_number(value: object) -> bool:
    """A real int or float, never a bool (a JSON true is not a coordinate)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def payload_has_point(payload: object) -> bool:
    """True when a stored location payload holds two real coordinates."""
    return isinstance(payload, dict) and _is_number(payload.get("lat")) and _is_number(payload.get("long"))


# The kinds that carry a map point, and so a map picture (src/map_preview.py).
# The picture is the file of the kind's own media row, named by its point.
MAP_PREVIEW_TYPES = ("geo", "venue", "geo_live")

# ``map_<16 hex>.jpg`` or ``.png``. No name an older release wrote on these
# rows (``<id>_<timestamp>.bin``) can match, so a row holds a picture exactly
# when its file name has this shape.
_MAP_PREVIEW_NAME_RE = re.compile(r"^map_[0-9a-f]{16}\.(?:jpg|png)$")


def is_map_preview_name(file_name: object) -> bool:
    """True when ``file_name`` (a bare name or a path) is a map picture's name."""
    if not isinstance(file_name, str) or not file_name:
        return False
    return _MAP_PREVIEW_NAME_RE.match(os.path.basename(file_name.replace("\\", "/"))) is not None


# The ``skip_reason`` of a location row Telegram serves no picture for (it
# refused the point, no longer serves the message, or sent no point it can
# draw). It takes the row off backfill-payloads' picture list, so a refusal is
# asked once, not on every run. 14 characters: the column holds 16.
MAP_NOT_SERVED_REASON = "map_not_served"

# The kinds backfill-payloads re-reads, each stored under the raw_data key of
# the same name. Releases before the payload was kept stored only a media row
# for a location or a contact, and a contact row also points at the vCard file
# Telethon wrote in place of a payload.
PAYLOAD_BACKFILL_TYPES = ("contact", "geo", "geo_live", "venue")

# A vCard Telethon wrote is a few hundred bytes. Anything far larger is not one
# of those files, so it is not read at all.
VCARD_MAX_BYTES = 64 * 1024


def contact_payload_from_vcard(data: bytes) -> dict | None:
    """raw_data["contact"] from a vCard file Telethon wrote, or None when it does not parse.

    Older releases asked Telethon to "download" a shared contact, and Telethon
    wrote this file in place of a payload (``_download_contact``):

        BEGIN:VCARD / VERSION:4.0 / N:{first};{last};;; / FN:{first} {last} /
        TEL;TYPE=cell;VALUE=uri:tel:+{phone} / END:VCARD

    Telethon puts the first name first in N, against the vCard standard, and
    it wrote every one of these files, so N is read in Telethon's order. It
    also put a "+" in front of the number Telegram sent; that one "+" comes
    off, so the stored number matches a live capture. The whole text is kept
    under ``vcard``. Nothing here is logged: a name and a phone are message
    content.
    """
    if not isinstance(data, (bytes, bytearray)) or not data or len(data) > VCARD_MAX_BYTES:
        return None
    try:
        text = bytes(data).decode("utf-8")
    except UnicodeDecodeError:
        return None
    # Unfold continuation lines (RFC 6350 3.2) before reading properties.
    lines: list[str] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if line[:1] in (" ", "\t") and lines:
            lines[-1] += line[1:]
        elif line:
            lines.append(line)
    if not lines or lines[0].strip().upper() != "BEGIN:VCARD":
        return None
    names: list[str] | None = None
    full_name: str | None = None
    phone: str | None = None
    for line in lines:
        prop, sep, value = line.partition(":")
        if not sep:
            continue
        name = prop.split(";", 1)[0].strip().upper()
        if name == "N" and names is None:
            names = value.split(";")
        elif name == "FN" and full_name is None:
            full_name = value.strip()
        elif name == "TEL" and phone is None:
            number = value.strip()
            if number.lower().startswith("tel:"):
                number = number[4:]
            if number.startswith("+"):
                number = number[1:]
            phone = number
    first = names[0].strip() if names else (full_name or "")
    last = names[1].strip() if names and len(names) > 1 else ""
    if not first and not last and not phone:
        return None
    return {"first_name": first, "last_name": last, "phone_number": phone or "", "vcard": text}


def extract_topic_id(message: object) -> int | None:
    """Extract forum topic ID from a Telegram message's reply_to metadata.

    Forum messages carry the topic ID in reply_to.reply_to_top_id.
    When that field is absent (e.g. topic-creating service messages),
    reply_to.reply_to_msg_id is used as a fallback.

    Returns None for non-forum messages or messages without reply_to.
    """
    if not message.reply_to or not getattr(message.reply_to, "forum_topic", False):
        return None
    topic_id = getattr(message.reply_to, "reply_to_top_id", None)
    if topic_id is None:
        topic_id = getattr(message.reply_to, "reply_to_msg_id", None)
    return topic_id


# Two Telethon class names do not snake_case into the name the stored format uses.
# The stored vocabulary follows Telegram's own Bot API names, which is what the
# viewer renders against: MessageEntityStrike is "strikethrough" there, and a
# mention by user id is displayed exactly like a plain mention.
_ENTITY_TYPE_ALIASES = {"strike": "strikethrough", "mention_name": "mention"}


def _entity_type(entity: object) -> str:
    """Normalize a Telethon ``MessageEntity`` class name to the stored type (#402).

    ``MessageEntityTextUrl`` -> ``"text_url"``, ``MessageEntityBold`` ->
    ``"bold"`` — mirrors ``_service_action_type`` above, then applies the
    aliases above so the stored name matches what the viewer renders.
    """
    name = type(entity).__name__.removeprefix("MessageEntity")
    snake = re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()
    return _ENTITY_TYPE_ALIASES.get(snake, snake)


def serialize_message_entity(entity: object) -> dict:
    """Convert one Telethon ``MessageEntity`` to the raw_data.entities shape (#402).

    Offsets and lengths are UTF-16 code units into the text they came with.
    """
    data: dict[str, object] = {
        "type": _entity_type(entity),
        "offset": entity.offset,
        "length": entity.length,
    }
    url = getattr(entity, "url", None)
    if url:
        data["url"] = url
    user_id = getattr(entity, "user_id", None)
    if user_id is not None:
        data["user_id"] = user_id
    language = getattr(entity, "language", None)
    if language:
        data["language"] = language
    # A custom (premium) emoji: the id its picture is fetched by (custom_emoji.py).
    document_id = getattr(entity, "document_id", None)
    if isinstance(document_id, int) and not isinstance(document_id, bool):
        data["document_id"] = document_id
    return data


def bare_peer_id(chat_id: int) -> int:
    """Return the unmarked positive Telegram peer id for any marked or unmarked id."""
    if chat_id >= 0:
        return chat_id
    neg = -chat_id
    if neg > 1000000000000:
        return neg - 1000000000000
    return neg


def normalize_configured_chat_ids(configured: set[int], existing_ids: set[int]) -> tuple[set[int], int, int]:
    """Auto-correct filter ids whose peer-type prefix disagrees with the archive.

    A chat id copied without its prefix (a channel id missing ``-100``, a basic
    group missing ``-``) or with a wrong one (a user id written with ``-`` or
    ``-100``) otherwise matches nothing, which for exclude and skip lists is the
    dangerous direction: capture continues while the configuration says it
    should not. An entry present in ``existing_ids`` is kept; an absent entry
    whose bare peer id matches exactly ONE other form in ``existing_ids`` is
    rewritten to that form; ambiguous collisions and ids not archived yet are
    kept untouched. Returns ``(normalized, corrected_count, unresolved_count)``;
    callers log counts, never ids.
    """
    normalized: set[int] = set()
    corrected = 0
    unresolved = 0
    for chat_id in configured:
        if chat_id in existing_ids:
            normalized.add(chat_id)
            continue
        bare = bare_peer_id(chat_id)
        if bare > 0:
            matches = [
                cand for cand in (bare, -bare, -1000000000000 - bare) if cand != chat_id and cand in existing_ids
            ]
            if len(matches) == 1:
                corrected += 1
                normalized.add(matches[0])
                continue
        unresolved += 1
        normalized.add(chat_id)
    return normalized, corrected, unresolved


def message_edit_hide(message: object) -> int:
    """Telegram's ``edit_hide`` flag as the archive stores it: 1 or 0.

    MTProto sets the flag when a message must be shown as not edited even
    though its ``edit_date`` is set, which is what Telegram does when only the
    reactions changed. The ``is True`` check keeps a MagicMock fixture at 0.
    """
    return 1 if getattr(message, "edit_hide", None) is True else 0


def message_seen_at(message: object) -> datetime | None:
    """When the state a read of ``message`` shows was current: its edit date, else its send date.

    Unlike media_read_date this counts a hidden edit too: Telegram moves a live
    location by hidden edits, and the position the read shows dates from the
    last of them.
    """
    edit_date = getattr(message, "edit_date", None)
    if isinstance(edit_date, datetime):
        return edit_date
    date = getattr(message, "date", None)
    return date if isinstance(date, datetime) else None


def media_read_date(message: object) -> datetime | None:
    """When the media a read of ``message`` shows became current, as far as the read tells.

    Its edit date when Telegram shows the edit, else its send date: the rule
    ``message_versions`` dates a text by.
    """
    edit_date = getattr(message, "edit_date", None)
    if isinstance(edit_date, datetime) and not message_edit_hide(message):
        return edit_date
    date = getattr(message, "date", None)
    return date if isinstance(date, datetime) else None


def media_file_id(media: object) -> str | None:
    """Telegram's id of the photo or document behind a message's media, as a string.

    The identity of the file itself: an edit that replaces the media gives the
    message a new photo or document with a new id, while a caption edit keeps
    it. None when the media carries no file (a poll, a location, a link
    preview, which the fork does not download) or the file is inaccessible.
    Truthy guards, not hasattr: an expired view-once photo keeps a ``photo``
    attribute that is None.
    """
    file_id = None
    photo = getattr(media, "photo", None)
    document = getattr(media, "document", None)
    if photo:
        file_id = getattr(photo, "id", None)
    elif document:
        file_id = getattr(document, "id", None)
    if not isinstance(file_id, (int, str)) or isinstance(file_id, bool):
        return None
    return str(file_id)


# The Telegram file id a stored file name starts with: the writers name files
# ``<file_id>_<original name>`` or ``<file_id>.<ext>``. Telegram's photo and
# document ids are random 64-bit numbers, so a real one has 15 to 19 digits.
# A name a sender chose can start with a long number too (a millisecond
# timestamp has 13 digits, a scanner's date and time 14), so only 15 to 20
# digits count. A name that still matches by chance replaces nothing by itself:
# a replacement also needs an edit Telegram shows.
_STORED_FILE_ID_RE = re.compile(r"^(-?[0-9]{15,20})[._]")


def stored_media_file_id(telegram_file_id: str | None, file_name: str | None) -> str | None:
    """The Telegram file id an archived media row holds, or None when unknown.

    Rows written since migration 023 carry it in ``telegram_file_id``. Older
    rows carry it as the first part of their file name, so it is read from
    there. Unknown stays unknown: a row with no file name, or a name of
    another shape.
    """
    if telegram_file_id:
        return str(telegram_file_id)
    if not file_name:
        return None
    match = _STORED_FILE_ID_RE.match(file_name)
    return match.group(1) if match else None


def message_formatting(message: object) -> dict:
    """The formatting keys a read of ``message`` carries, in ``raw_data`` shape.

    The same contract the sweep writer stores: ``raw_text`` beside the
    ``entities`` that index into it (UTF-16 offsets), and the block tree of a
    Rich Text Editor message. A message with no formatting carries an empty
    ``entities`` list, so the text is known to have none and a later edit that
    adds some is an edit; an absent key (a row from an older release) reads as
    unknown.
    """
    # Imported here: rich_message imports this module.
    from .rich_message import render_rich_message, rich_message_of, rich_message_payload

    rich = rich_message_of(message)
    if rich is not None:
        rich_text, rich_entities = render_rich_message(rich)
        return {"raw_text": rich_text, "entities": rich_entities or [], "rich_message": rich_message_payload(rich)}
    entities = getattr(message, "entities", None)
    if not isinstance(entities, (list, tuple)) or not entities:
        return {"entities": []}
    raw_text = getattr(message, "raw_text", None)
    formatting: dict = {"entities": [serialize_message_entity(entity) for entity in entities]}
    if isinstance(raw_text, str):
        formatting["raw_text"] = raw_text
    return formatting


def extract_poll_results(results: object) -> dict | None:
    """A poll's results as ``raw_data["poll"]["results"]`` holds them, or None.

    ``results`` is the ``PollResults`` Telegram sends beside a poll, and alone
    in an ``UpdateMessagePoll``. Each option's vote count comes with its option
    bytes in base64. Telegram leaves the per-option counts out while the
    account has not voted, and the list is then empty; ``total_voters`` is None
    when Telegram did not send it. None on a payload that does not parse, so a
    broken one never stands for "no votes".
    """
    if results is None:
        return None
    import base64

    try:
        results_list = []
        for r in getattr(results, "results", None) or ():
            results_list.append(
                {
                    "option": base64.b64encode(r.option).decode("ascii"),
                    "voters": r.voters,
                    "correct": r.correct,
                }
            )
        return {"total_voters": getattr(results, "total_voters", None), "results": results_list}
    except Exception as e:
        logger.warning(f"Error parsing poll results: {type(e).__name__}")
        return None


def _text_of(value: object) -> str:
    """A ``TextWithEntities`` (or plain string) as its plain text."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    text = getattr(value, "text", None)
    return text if isinstance(text, str) else str(value)


def extract_poll_state(poll: object, results: object) -> dict:
    """A poll as ``raw_data["poll"]`` holds it: the question, answers, flags and results.

    The backup stores this shape when it first captures a poll, and
    ``message_snapshots`` keeps later states in it. ``poll`` may be None (an
    ``UpdateMessagePoll`` can carry the results alone): only ``results`` is
    filled then.
    """
    import base64

    results_data = extract_poll_results(results)
    if poll is None:
        return {"results": results_data}
    return {
        "id": getattr(poll, "id", None),
        "question": _text_of(getattr(poll, "question", "")),
        "answers": [
            {
                "text": _text_of(getattr(a, "text", "")),
                "option": base64.b64encode(a.option).decode("ascii"),
            }
            for a in getattr(poll, "answers", None) or ()
        ],
        "closed": getattr(poll, "closed", None),
        "public_voters": getattr(poll, "public_voters", None),
        "multiple_choice": getattr(poll, "multiple_choice", None),
        "quiz": getattr(poll, "quiz", None),
        "results": results_data,
    }


def extract_media_poll(media: object) -> dict | None:
    """The poll of a ``MessageMediaPoll`` in ``raw_data["poll"]`` shape, or None for any other media."""
    if media.__class__.__name__ != "MessageMediaPoll":
        return None
    return extract_poll_state(getattr(media, "poll", None), getattr(media, "results", None))
