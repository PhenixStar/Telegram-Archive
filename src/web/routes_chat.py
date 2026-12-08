"""Chat, message, search, folder, topic, and density routes."""

import csv
import io
import json
import time
from datetime import datetime, timedelta
from typing import Annotated
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from .. import __version__, export_html
from ..db.adapter_changes import parse_utc_timestamp
from ..db.adapter_sync import (
    PER_CHAT_MEDIA_BYTES_KEY,
    PER_CHAT_MEDIA_COUNTS_KEY,
    PER_CHAT_MESSAGE_COUNTS_KEY,
    PER_CHAT_STATS_KEYS,
)
from ..message_utils import normalize_media_path
from . import dependencies as deps
from .dependencies import (
    UserContext,
    get_user_chat_ids,
    logger,
    require_auth,
    require_master,
)
from .media_utils import THUMBNAIL_EXTENSIONS

router = APIRouter()


def _parse_iso_date(value: str | None, param_name: str) -> datetime | None:
    """Parse an ISO 8601 query param to a naive datetime, or None when absent.

    A timezone-aware value converts to naive by dropping the offset (the
    stored ``Message.date`` is already naive), matching the convention this
    endpoint family already used before this helper existed.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo:
            parsed = parsed.replace(tzinfo=None)
        return parsed
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid {param_name} format. Use ISO 8601.")


# ---------------------------------------------------------------------------
# Avatar helpers
# ---------------------------------------------------------------------------

import glob
import os

_avatar_cache: dict[tuple[int, int | None, bool], str | None] = {}
_avatar_cache_time: datetime | None = None
AVATAR_CACHE_TTL_SECONDS = 300


def _avatar_files(chat_id: int, chat_type: str) -> tuple[str, list[str]]:
    """The avatar folder for a chat and every avatar file stored for it."""
    avatar_folder = "users" if chat_type == "private" else "chats"
    avatar_dir = os.path.join(deps.config.media_path, "avatars", avatar_folder)
    if not os.path.isdir(avatar_dir):
        return avatar_folder, []
    matches = glob.glob(os.path.join(avatar_dir, f"{chat_id}_*.jpg"))
    legacy_path = os.path.join(avatar_dir, f"{chat_id}.jpg")
    if os.path.exists(legacy_path):
        matches.append(legacy_path)
    return avatar_folder, matches


def _avatar_photo_id(path: str) -> int | None:
    """Photo id from a ``<chat>_<photo>.jpg`` avatar file name, None for other names."""
    stem = os.path.splitext(os.path.basename(path))[0]
    _, _, suffix = stem.partition("_")
    return int(suffix) if suffix.isdigit() else None


def _find_avatar_path(
    chat_id: int, chat_type: str, photo_id: int | None = None, removed: bool = False
) -> str | None:
    """Relative path of the avatar to show for a chat.

    The recorded current photo wins when its file is on disk; a recorded removal
    shows none; otherwise (nothing recorded, or the file not downloaded yet) the
    newest avatar file.
    """
    if removed:
        return None
    avatar_folder, matches = _avatar_files(chat_id, chat_type)
    if photo_id is not None:
        for path in matches:
            if _avatar_photo_id(path) == photo_id:
                return f"avatars/{avatar_folder}/{os.path.basename(path)}"
    if matches:
        newest_avatar = max(matches, key=os.path.getmtime)
        return f"avatars/{avatar_folder}/{os.path.basename(newest_avatar)}"
    return None


def _get_cached_avatar_path(
    chat_id: int, chat_type: str, photo_id: int | None = None, removed: bool = False
) -> str | None:
    """Get avatar path with caching (keyed on the recorded photo, so a change shows at once)."""
    global _avatar_cache, _avatar_cache_time

    if _avatar_cache_time and (datetime.utcnow() - _avatar_cache_time).total_seconds() > AVATAR_CACHE_TTL_SECONDS:
        _avatar_cache.clear()
        _avatar_cache_time = None

    key = (chat_id, photo_id, removed)
    if key in _avatar_cache:
        return _avatar_cache[key]

    avatar_path = _find_avatar_path(chat_id, chat_type, photo_id, removed)
    # A recorded photo whose file has not landed yet is not cached, so the real
    # photo shows as soon as it downloads.
    if photo_id is None or (avatar_path and _avatar_photo_id(avatar_path) == photo_id):
        _avatar_cache[key] = avatar_path
        if _avatar_cache_time is None:
            _avatar_cache_time = datetime.utcnow()

    return avatar_path


async def _attach_avatar_urls(chats: list[dict]) -> None:
    """Set ``avatar_url`` on each chat dict, one history query for the whole page."""
    unrecorded = [c["id"] for c in chats if c.get("avatar_photo_id") is None]
    try:
        with_history = await deps.db.get_chat_ids_with_avatar_history(unrecorded)
    except Exception as e:
        # Fail open to the newest-file answer rather than hiding every avatar.
        logger.warning(f"Avatar history lookup failed: {e}")
        with_history = set()
    for chat in chats:
        try:
            photo_id = chat.get("avatar_photo_id")
            avatar_path = _get_cached_avatar_path(
                chat["id"],
                chat.get("type", "private"),
                photo_id,
                removed=photo_id is None and chat["id"] in with_history,
            )
            chat["avatar_url"] = f"/media/{avatar_path}" if avatar_path else None
        except Exception as e:
            logger.error(f"Error finding avatar for chat {chat.get('id')}: {e}")
            chat["avatar_url"] = None


# ---------------------------------------------------------------------------
# Chat list and info
# ---------------------------------------------------------------------------


@router.get("/api/chats")
async def get_chats(
    user: UserContext = Depends(require_auth),
    limit: int = Query(50, ge=1, le=1000, description="Number of chats to return"),
    offset: int = Query(0, ge=0, description="Offset for pagination"),
    search: str = Query(None, description="Search query for chat names/usernames"),
    archived: bool | None = Query(None, description="Filter by archived status"),
    folder_id: int | None = Query(None, description="Filter by folder ID"),
    folder_ids: list[int] | None = Query(None, description="Filter by multiple folder IDs (union)"),
):
    """Get chats with metadata, paginated. Returns most recent chats first."""
    try:
        effective_folder_ids = folder_ids if folder_ids else None
        user_chat_ids = get_user_chat_ids(user)
        if user_chat_ids is not None:
            chats = await deps.db.get_all_chats(
                search=search,
                archived=archived,
                folder_id=folder_id,
                folder_ids=effective_folder_ids,
            )
            chats = [c for c in chats if c["id"] in user_chat_ids]
            total = len(chats)
            chats = chats[offset : offset + limit]
        else:
            chats = await deps.db.get_all_chats(
                limit=limit,
                offset=offset,
                search=search,
                archived=archived,
                folder_id=folder_id,
                folder_ids=effective_folder_ids,
            )
            total = await deps.db.get_chat_count(
                search=search,
                archived=archived,
                folder_id=folder_id,
                folder_ids=effective_folder_ids,
            )

        await _attach_avatar_urls(chats)

        return {
            "chats": chats,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(chats) < total,
        }
    except Exception as e:
        logger.error(f"Error fetching chats: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/chats/{chat_id}")
async def get_chat_info(
    chat_id: int,
    user: UserContext = Depends(require_auth),
):
    """Get a single chat by ID (for permalink navigation)."""
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is not None and chat_id not in user_chat_ids:
        raise HTTPException(status_code=404, detail="Chat not found")
    chat = await deps.db.get_chat_by_id(chat_id)
    if not chat:
        raise HTTPException(status_code=404, detail="Chat not found")
    await _attach_avatar_urls([chat])
    return chat


@router.get("/api/chats/{chat_id}/avatars")
async def get_chat_avatars(
    chat_id: int,
    user: UserContext = Depends(require_auth),
):
    """The current profile photo and every previous one archived for a chat.

    Previous photos are the avatar files on disk (each photo id keeps its own
    file) dated by avatar_history where a sighting was recorded, newest first.
    """
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is not None and chat_id not in user_chat_ids:
        raise HTTPException(status_code=404, detail="Chat not found")
    chat = await deps.db.get_chat_by_id(chat_id)
    if not chat:
        raise HTTPException(status_code=404, detail="Chat not found")

    history = await deps.db.get_avatar_history(chat_id)
    photo_id = chat.get("avatar_photo_id")
    removed = photo_id is None and bool(history)
    current = _find_avatar_path(chat_id, chat.get("type", "private"), photo_id, removed)

    last_seen: dict[int, datetime] = {}
    for sighting in history:  # newest first: keep each photo's latest sighting
        if sighting["photo_id"] is not None:
            last_seen.setdefault(sighting["photo_id"], sighting["seen_at"])

    avatar_folder, files = _avatar_files(chat_id, chat.get("type", "private"))
    previous = []
    for path in files:
        relative = f"avatars/{avatar_folder}/{os.path.basename(path)}"
        if relative == current:
            continue
        file_photo_id = _avatar_photo_id(path)
        seen_at = last_seen.get(file_photo_id) if file_photo_id is not None else None
        sort_time = seen_at or datetime.utcfromtimestamp(os.path.getmtime(path))
        previous.append(
            (
                sort_time,
                {
                    "url": f"/media/{relative}",
                    # A string: photo ids exceed JavaScript's safe integer range.
                    "photo_id": str(file_photo_id) if file_photo_id is not None else None,
                    "seen_at": seen_at.isoformat() if seen_at else None,
                },
            )
        )
    previous.sort(key=lambda pair: pair[0], reverse=True)
    return {
        "current": f"/media/{current}" if current else None,
        "removed": removed,
        "previous": [item for _, item in previous],
    }


async def _attach_removed_reactions(chat_id: int, messages: list[dict]) -> None:
    """Set ``removed_reactions`` on each row: the reactions taken back, newest first.

    One entry per emoji (``get_removed_reactions``): ``count`` is how many went,
    ``count_before`` the count before the drop (higher for a partial drop),
    ``removed_at`` when the archive saw it and ``back_at`` when an emoji taken
    back completely was seen again. Never a reactor id. The caller has already
    checked the chat, and the read is bound to it.
    """
    ids = [msg["id"] for msg in messages if isinstance(msg, dict) and msg.get("id") is not None]
    removed = await deps.db.get_removed_reactions(chat_id, ids) if ids else {}
    for msg in messages:
        if isinstance(msg, dict):
            msg["removed_reactions"] = removed.get(msg.get("id"), [])


def media_version_url(chat_id: int, message_id: int, number: int) -> str:
    """The URL of an earlier media of a message (``routes_media.serve_media_version``)."""
    return f"/api/chats/{chat_id}/messages/{message_id}/media-versions/{number}"


def _shape_version_media(media: dict, chat_id: int, message_id: int) -> None:
    """Turn an earlier media row into what the viewer gets: a ``url`` instead of the path.

    The URL names the chat, the message and the media's position among the
    message's earlier media, so no stored path or archive-wide id is sent. A
    file that was never downloaded gets no URL.
    """
    has_file = bool(media.pop("file_path", None)) and bool(media.get("downloaded"))
    media.pop("id", None)
    number = media.pop("number", None)
    media["url"] = media_version_url(chat_id, message_id, number) if has_file and number else None


@router.get("/api/chats/{chat_id}/messages")
async def get_messages(
    chat_id: int,
    user: UserContext = Depends(require_auth),
    limit: int = 50,
    offset: int = 0,
    search: str | None = None,
    before_date: str | None = None,
    before_id: int | None = None,
    after_date: str | None = None,
    after_id: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    topic_id: int | None = None,
    deleted_only: bool = False,
    edited_only: bool = False,
):
    """Get messages for a specific chat with user and media info.

    ``deleted_only=true`` keeps only the messages deleted in Telegram that the
    archive kept (``is_deleted=1``), newest first. It reads, never writes, and
    runs after the chat-access check above, so it cannot widen what a viewer sees.

    ``edited_only=true`` does the same for edits: the messages Telegram marks
    as edited (``edit_date`` set and ``edit_hide`` not) or with at least one
    earlier version kept. The same read-only narrowing, inside the same chat.

    Every row carries ``removed_reactions`` (``_attach_removed_reactions``).
    """
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is not None and chat_id not in user_chat_ids:
        raise HTTPException(status_code=403, detail="Access denied")

    if before_date and after_date:
        raise HTTPException(status_code=400, detail="Cannot use both before_date and after_date")

    parsed_before_date = _parse_iso_date(before_date, "before_date")
    parsed_after_date = _parse_iso_date(after_date, "after_date")
    parsed_date_from = _parse_iso_date(date_from, "date_from")
    parsed_date_to = _parse_iso_date(date_to, "date_to")

    try:
        messages = await deps.db.get_messages_paginated(
            chat_id=chat_id,
            limit=limit,
            offset=offset,
            search=search,
            before_date=parsed_before_date,
            before_id=before_id,
            after_date=parsed_after_date,
            after_id=after_id,
            date_from=parsed_date_from,
            date_to=parsed_date_to,
            topic_id=topic_id,
            deleted_only=deleted_only,
            edited_only=edited_only,
        )
        await _attach_removed_reactions(chat_id, messages)
        return messages
    except Exception as e:
        logger.error(f"Error fetching messages: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/chats/{chat_id}/messages/{message_id}/versions")
async def get_message_versions(
    chat_id: int,
    message_id: int,
    user: UserContext = Depends(require_auth),
    limit: int = Query(100, ge=1, le=500),
):
    """Get preserved previous versions for a message, newest first.

    Each version carries its own formatting (``entities``, ``rich_message``),
    ``captured_at`` and ``source``. A version whose photo or file a later edit
    replaced carries it as ``media``: each item gets a ``url`` to the earlier
    file (``serve_media_version``) when it was downloaded, and the stored path
    and the archive's row id never leave the server.
    """
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is not None and chat_id not in user_chat_ids:
        raise HTTPException(status_code=403, detail="Access denied")

    try:
        versions = await deps.db.get_message_versions(chat_id=chat_id, message_id=message_id, limit=limit)
        for version in versions:
            for media in version.get("media") or ():
                _shape_version_media(media, chat_id, message_id)
        return versions
    except Exception as e:
        logger.error(f"Error fetching message versions: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/chats/{chat_id}/pinned")
async def get_pinned_messages(chat_id: int, user: UserContext = Depends(require_auth)):
    """Get all pinned messages for a chat, ordered by date descending."""
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is not None and chat_id not in user_chat_ids:
        raise HTTPException(status_code=403, detail="Access denied")

    try:
        pinned_messages = await deps.db.get_pinned_messages(chat_id)
        # The pinned query does not join the users table's deletion column, so
        # it is filled in here: a message names a deleted sender the same way
        # everywhere else in the API.
        await deps.db.attach_sender_deletions(pinned_messages)
        return pinned_messages
    except Exception as e:
        logger.error(f"Error fetching pinned messages: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/chats/{chat_id}/messages/{msg_id}/context")
async def get_message_context(
    chat_id: int,
    msg_id: int,
    user: UserContext = Depends(require_auth),
):
    """Get messages around a target message for permalink navigation."""
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is not None and chat_id not in user_chat_ids:
        raise HTTPException(status_code=403, detail="Access denied")

    try:
        result = await deps.db.get_messages_around(chat_id, msg_id, count=50)
        if not result:
            raise HTTPException(status_code=403, detail="Access denied")
        await _attach_removed_reactions(chat_id, result.get("messages") or [])
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching message context: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/search")
async def search_messages_global(
    q: str,
    chat_id: int | None = None,
    limit: int = 50,
    offset: int = 0,
    user: UserContext = Depends(require_auth),
):
    """Cross-chat FTS5 search with access control. Falls back to ILIKE."""
    limit = min(max(limit, 1), 200)
    offset = max(offset, 0)
    if len(q) > 200:
        raise HTTPException(status_code=400, detail="Query too long (max 200 chars)")
    if not q.strip():
        return {"results": [], "total": 0, "method": "none", "has_more": False}

    allowed_chat_ids = get_user_chat_ids(user)
    status = await deps.db.get_fts_status()

    if status == "ready":
        results = await deps.db.search_messages_fts(q, chat_id, allowed_chat_ids, limit, offset)
        total = await deps.db.count_fts_matches(q, chat_id, allowed_chat_ids)
        method = "fts"
    else:
        if chat_id is None:
            return {
                "results": [],
                "total": 0,
                "method": "ilike",
                "has_more": False,
                "fts_status": status or "not_initialized",
            }
        if allowed_chat_ids is not None and chat_id not in allowed_chat_ids:
            raise HTTPException(status_code=403, detail="Access denied")
        results = await deps.db.get_messages_paginated(chat_id, limit, offset, search=q)
        # Every hit of the query, not just this page: the same predicate counted.
        total = await deps.db.count_messages_for_search(chat_id, search=q)
        method = "ilike"

    return {
        "results": results,
        "total": total,
        "method": method,
        "has_more": len(results) == limit,
    }


@router.get("/api/chats/{chat_id}/messages/search-count")
async def count_chat_search(
    chat_id: int,
    user: UserContext = Depends(require_auth),
    search: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    topic_id: int | None = None,
    deleted_only: bool = False,
    edited_only: bool = False,
):
    """The size of the chat's filtered message list, for the viewer's "1 of N".

    Takes the filters ``/api/chats/{chat_id}/messages`` takes (search text, date
    range, forum topic, deleted-only, edited-only) and counts with the same WHERE
    clause, so N always describes the rows those pages return. The same access
    check as the messages route: a viewer counts only inside a chat they can open.
    """
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is not None and chat_id not in user_chat_ids:
        raise HTTPException(status_code=403, detail="Access denied")
    if search is not None and len(search) > 500:
        raise HTTPException(status_code=400, detail="Query too long (max 500 chars)")

    parsed_date_from = _parse_iso_date(date_from, "date_from")
    parsed_date_to = _parse_iso_date(date_to, "date_to")
    try:
        count = await deps.db.count_messages_for_search(
            chat_id,
            search=search or None,
            topic_id=topic_id,
            deleted_only=deleted_only,
            edited_only=edited_only,
            date_from=parsed_date_from,
            date_to=parsed_date_to,
        )
    except Exception as e:
        logger.error(f"Error counting chat search: {type(e).__name__}")
        raise HTTPException(status_code=500, detail="Internal server error")
    return {"count": count}


@router.get("/api/fts/status")
async def get_fts_status(user: UserContext = Depends(require_auth)):
    """Get current FTS index build status."""
    status = await deps.db.get_fts_status()
    return {"status": status or "not_initialized"}


@router.get("/api/folders")
async def get_folders(user: UserContext = Depends(require_auth)):
    """Get chat folders with counts, scoped to user's allowed chats."""
    try:
        user_chat_ids = get_user_chat_ids(user)
        if user_chat_ids is None:
            folders = await deps.db.get_all_folders()
        else:
            folders = await deps.db.get_all_folders(chat_ids=user_chat_ids)
        return {"folders": folders}
    except Exception as e:
        logger.error(f"Error fetching folders: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/chats/{chat_id}/topics")
async def get_chat_topics(chat_id: int, user: UserContext = Depends(require_auth)):
    """Get forum topics for a chat."""
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is not None and chat_id not in user_chat_ids:
        raise HTTPException(status_code=403, detail="Access denied")

    try:
        topics = await deps.db.get_forum_topics(chat_id)
        return {"topics": topics}
    except Exception as e:
        logger.error(f"Error fetching topics: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/archived/count")
async def get_archived_count(user: UserContext = Depends(require_auth)):
    """Get the number of archived chats."""
    try:
        user_chat_ids = get_user_chat_ids(user)
        if user_chat_ids is not None:
            all_archived = await deps.db.get_all_chats(archived=True)
            count = sum(1 for c in all_archived if c["id"] in user_chat_ids)
        else:
            count = await deps.db.get_archived_chat_count()
        return {"count": count}
    except Exception as e:
        logger.error(f"Error fetching archived count: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


def _scoped_chat_values(raw: object, visible: set[int]) -> dict[int, int] | None:
    """The entries of one cached per-chat map that a viewer may see.

    Fail closed: a missing or malformed map yields None (the caller then omits
    the figure rather than falling back to archive-wide totals), and entries
    whose key is not a chat id or whose value is not a plain int are skipped.
    """
    if not isinstance(raw, dict):
        return None
    values: dict[int, int] = {}
    for key, value in raw.items():
        try:
            chat_id = int(key)
        except (TypeError, ValueError):
            continue
        # bool is an int subclass, and a JSON `true` is not a count.
        if chat_id in visible and isinstance(value, int) and not isinstance(value, bool):
            values[chat_id] = value
    return values


def _scope_stats_to_user(stats: dict, visible: set[int] | None) -> None:
    """Strip the per-chat maps and, for a restricted viewer, rescope the figures.

    The maps are keyed by chat id, so they never reach a browser (they would
    list every archived chat and its size to a viewer limited to a few). A
    viewer restricted to some chats (share token, viewer account,
    DISPLAY_CHAT_IDS) sees counts computed from its own chats only; figures the
    cached blob cannot scope (one written before the media maps existed) are
    omitted, and the UI hides them.
    """
    maps = {key: stats.pop(key, None) for key in PER_CHAT_STATS_KEYS}
    if visible is None:
        return
    messages = _scoped_chat_values(maps[PER_CHAT_MESSAGE_COUNTS_KEY], visible) or {}
    stats["chats"] = len(messages)
    stats["messages"] = sum(messages.values())
    media_files = _scoped_chat_values(maps[PER_CHAT_MEDIA_COUNTS_KEY], visible)
    media_bytes = _scoped_chat_values(maps[PER_CHAT_MEDIA_BYTES_KEY], visible)
    if media_files is None or media_bytes is None:
        stats.pop("media_files", None)
        stats.pop("total_size_mb", None)
    else:
        stats["media_files"] = sum(media_files.values())
        stats["total_size_mb"] = float(round(sum(media_bytes.values()) / (1024 * 1024), 2))


_VISIBLE_BYTES_TTL_SECONDS = 300
_visible_bytes_cache: dict[frozenset[int], tuple[float, int]] = {}


async def _distinct_visible_size_mb(visible: set[int], archive_mb: object) -> float:
    """A restricted viewer's storage as its own distinct files, in MB.

    The per-chat byte maps count a file once per chat it appears in, so summing
    them overstates a viewer whose chats repost the same media. The scan reads
    every media row of the viewer's chats, hence the short cache. Declared sizes
    can run past real disk use, so the figure never exceeds the archive total.
    """
    key = frozenset(visible)
    now = time.monotonic()
    hit = _visible_bytes_cache.get(key)
    if hit is not None and now - hit[0] < _VISIBLE_BYTES_TTL_SECONDS:
        visible_bytes = hit[1]
    else:
        visible_bytes = await deps.db.get_visible_media_bytes(set(visible))
        if len(_visible_bytes_cache) > 256:
            _visible_bytes_cache.clear()
        _visible_bytes_cache[key] = (now, visible_bytes)
    visible_mb = float(round(visible_bytes / (1024 * 1024), 2))
    if isinstance(archive_mb, (int, float)) and not isinstance(archive_mb, bool):
        visible_mb = min(visible_mb, float(archive_mb))
    return visible_mb


@router.get("/api/stats")
async def get_stats(user: UserContext = Depends(require_auth)):
    """Get cached backup statistics (fast, calculated daily)."""
    try:
        stats = await deps.db.get_cached_statistics()
        visible = deps.get_user_chat_ids(user)
        archive_mb = stats.get("total_size_mb")
        _scope_stats_to_user(stats, visible)
        if visible is not None and "total_size_mb" in stats:
            stats["total_size_mb"] = await _distinct_visible_size_mb(visible, archive_mb)
        stats["timezone"] = deps.config.viewer_timezone
        stats["stats_calculation_hour"] = deps.config.stats_calculation_hour
        stats["show_stats"] = deps.config.show_stats

        listener_active_since = await deps.db.get_metadata("listener_active_since")
        stats["listener_active"] = bool(listener_active_since)
        stats["listener_active_since"] = listener_active_since if listener_active_since else None

        # Check if a backup is currently in progress (written by backup engine)
        backup_in_progress = await deps.db.get_metadata("backup_in_progress")
        stats["backup_in_progress"] = backup_in_progress == "1"

        stats["push_notifications"] = deps.config.push_notifications
        stats["push_enabled"] = deps.push_manager is not None and deps.push_manager.is_enabled

        stats["enable_notifications"] = deps.config.enable_notifications or deps.config.push_notifications in ("basic", "full")

        return stats
    except Exception as e:
        logger.error(f"Error fetching stats: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/api/stats/refresh")
async def refresh_stats(user: UserContext = Depends(require_master)):
    """Manually trigger stats recalculation."""
    try:
        stats = await deps.db.calculate_and_store_statistics(storage_path=deps.config.backup_path)
        # Same rule as the read path: strip the per-chat maps and scope the
        # figures (a master can still be limited by DISPLAY_CHAT_IDS).
        _scope_stats_to_user(stats, deps.get_user_chat_ids(user))
        stats["timezone"] = deps.config.viewer_timezone
        return stats
    except Exception as e:
        logger.error(f"Error calculating stats: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/chats/{chat_id}/stats")
async def get_chat_stats(chat_id: int, user: UserContext = Depends(require_auth)):
    """Get statistics for a specific chat."""
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is not None and chat_id not in user_chat_ids:
        raise HTTPException(status_code=403, detail="Access denied")

    try:
        stats = await deps.db.get_chat_stats(chat_id)
        return stats
    except Exception as e:
        logger.error(f"Error getting chat stats: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/chats/{chat_id}/messages/by-date")
async def get_message_by_date(
    chat_id: int,
    user: UserContext = Depends(require_auth),
    date: str = Query(..., description="Date in YYYY-MM-DD format"),
    timezone: str = Query(None, description="Timezone for date interpretation (e.g., 'Europe/Madrid')"),
):
    """Find the first message on or after a specific date for navigation."""
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is not None and chat_id not in user_chat_ids:
        raise HTTPException(status_code=403, detail="Access denied")

    try:
        tz_str = timezone or deps.config.viewer_timezone or "UTC"
        try:
            user_tz = ZoneInfo(tz_str)
        except Exception:
            logger.warning(f"Invalid timezone '{tz_str}', falling back to UTC")
            user_tz = ZoneInfo("UTC")

        naive_date = datetime.strptime(date, "%Y-%m-%d")
        local_start_of_day = naive_date.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=user_tz)
        target_date = local_start_of_day.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)

        message = await deps.db.find_message_by_date_with_joins(chat_id, target_date)

        if not message:
            raise HTTPException(status_code=404, detail="No messages found for this date")

        return message
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error finding message by date: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/chats/{chat_id}/messages/dates")
async def get_message_dates(
    chat_id: int,
    user: UserContext = Depends(require_auth),
    month: str = Query(..., description="Month in YYYY-MM format"),
    timezone: str = Query(None, description="IANA timezone for local-day boundaries"),
    topic_id: int | None = Query(None, description="Optional forum topic id to scope the count"),
):
    """Return the local calendar dates that contain messages in a month.

    Advisory only: the viewer uses this to dot days that have messages. Each
    local day is converted to its UTC half-open range in the viewer's timezone
    so day boundaries match what the by-date jump would land on.
    """
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is not None and chat_id not in user_chat_ids:
        raise HTTPException(status_code=403, detail="Access denied")

    try:
        month_start = datetime.strptime(month, "%Y-%m")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid month format. Use YYYY-MM")

    tz_str = timezone or deps.config.viewer_timezone or "UTC"
    try:
        user_tz = ZoneInfo(tz_str)
    except Exception:
        logger.warning(f"Invalid timezone '{tz_str}', falling back to UTC")
        user_tz = ZoneInfo("UTC")

    if month_start.month == 12:
        next_month = datetime(month_start.year + 1, 1, 1)
    else:
        next_month = datetime(month_start.year, month_start.month + 1, 1)

    day_ranges: list[tuple[str, datetime, datetime]] = []
    current_day = month_start
    while current_day < next_month:
        following_day = current_day + timedelta(days=1)
        local_start = current_day.replace(tzinfo=user_tz)
        local_end = following_day.replace(tzinfo=user_tz)
        day_ranges.append(
            (
                current_day.strftime("%Y-%m-%d"),
                local_start.astimezone(ZoneInfo("UTC")).replace(tzinfo=None),
                local_end.astimezone(ZoneInfo("UTC")).replace(tzinfo=None),
            )
        )
        current_day = following_day

    try:
        dates = await deps.db.get_message_dates(chat_id, day_ranges, topic_id)
        return {"dates": dates}
    except Exception as e:
        logger.error(f"Error listing message dates: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/chats/{chat_id}/export")
async def export_chat(
    chat_id: int,
    format: str = Query("json", description="Export format: json, csv or html"),
    date_from: str | None = Query(None, description="Only messages on/after this date (ISO 8601)"),
    date_to: str | None = Query(None, description="Only messages on/before this date (ISO 8601)"),
    changed_since: str | None = Query(
        None, description="Only messages whose archive record changed at/after this time (ISO 8601, naive = UTC)"
    ),
    # Annotated, so a direct call (the tests make them) gets plain defaults, not Query objects.
    media: Annotated[str | None, Query(description="HTML only: media kinds to copy, comma separated")] = None,
    max_file_mb: Annotated[str | None, Query(description="HTML only: per-file limit in MB (1-3900)")] = None,
    players: Annotated[str | None, Query(description="HTML only: true (default) or false")] = None,
    user: UserContext = Depends(require_auth),
):
    """Export chat history to JSON, CSV or an offline HTML ZIP, optionally windowed by date or change time.

    ``date_from``/``date_to`` are both inclusive, matching the same params on
    ``GET .../messages`` — one date-range contract for the whole chat-history
    surface. ``changed_since`` keeps only the messages whose archive record
    changed at or after that instant (stored, deleted, edited, media
    replaced, poll/preview state, reactions), each with its whole history,
    so a scheduled export catches changes to old messages.

    Every message says what the archive kept: ``is_deleted``, ``deleted_at``,
    ``edit_date``, ``media`` (its current media) and ``versions`` (every
    earlier text and media, oldest first, whatever the version's date), read
    in one snapshot. The flat ``message_versions`` list of the JSON file stays
    for readers of it, filtered by each version's own date in the window.

    ``format=html`` answers a ZIP of HTML pages that open offline
    (``export_html``), streamed as it is written. ``media`` names the media
    kinds it copies (none when absent), ``max_file_mb`` the per-file limit (1
    to 3900, default 50; a larger file is drawn as a card saying so) and
    ``players`` whether audio and video play inside the page. Those three
    are refused with JSON and CSV, which keep exactly their old path.
    """
    if user.no_download:
        raise HTTPException(status_code=403, detail="Downloads disabled for this account")
    if format not in ("json", "csv", "html"):
        raise HTTPException(status_code=400, detail="Invalid format. Use 'json', 'csv' or 'html'")
    html_options = None
    if format == "html":
        try:
            html_options = export_html.parse_html_options(media, max_file_mb, players)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
    elif media is not None or max_file_mb is not None or players is not None:
        raise HTTPException(status_code=400, detail="media, max_file_mb and players apply to format=html only")
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is not None and chat_id not in user_chat_ids:
        raise HTTPException(status_code=403, detail="Access denied")

    parsed_date_from = _parse_iso_date(date_from, "date_from")
    parsed_date_to = _parse_iso_date(date_to, "date_to")
    if parsed_date_from is not None and parsed_date_to is not None and parsed_date_from > parsed_date_to:
        raise HTTPException(status_code=400, detail="date_from must be before date_to")
    try:
        parsed_changed_since = parse_utc_timestamp(changed_since) if changed_since is not None else None
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid changed_since timestamp. Use ISO 8601.") from None

    window = export_html.ExportWindow(
        date_from_text=date_from,
        date_to_text=date_to,
        date_from=parsed_date_from,
        date_to=parsed_date_to,
        changed_since=parsed_changed_since,
    )

    def _export_messages(with_file: bool = False):
        return deps.db.iter_messages_for_export_with_history(
            chat_id,
            date_from=parsed_date_from,
            date_to=parsed_date_to,
            changed_since=parsed_changed_since,
            with_file=with_file,
        )

    try:
        chat = await deps.db.get_chat_by_id(chat_id)
        if not chat:
            raise HTTPException(status_code=404, detail="Chat not found")

        _chat_name, safe_name = export_html.export_names(chat)

        if html_options is not None:
            return _html_export_response(chat, safe_name, html_options, window)

        if format == "csv":
            filename = f"{safe_name}_export.csv"

            async def iter_csv():
                buf = io.StringIO()
                writer = csv.writer(buf)
                # The first six columns keep their meaning and order: one row per
                # current media of a message (one row with empty media columns
                # when it has none). The rest say what the archive kept.
                writer.writerow(
                    [
                        "id",
                        "date",
                        "sender_name",
                        "text",
                        "media_type",
                        "media_file",
                        "media_id",
                        "is_deleted",
                        "deleted_at",
                        "edit_date",
                        "earlier_versions",
                    ]
                )
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate(0)

                async for msg in _export_messages(with_file=True):
                    common = [
                        msg.get("id", ""),
                        msg.get("date", ""),
                        msg.get("sender", {}).get("name", ""),
                        msg.get("text", "") or "",
                    ]
                    kept = [
                        1 if msg.get("is_deleted") else 0,
                        msg.get("deleted_at") or "",
                        msg.get("edit_date") or "",
                        len(msg.get("versions") or ()),
                    ]
                    for media in msg.get("media") or [None]:
                        media_columns = (
                            [media.get("type") or "", media.get("file_path") or "", media.get("media_id") or ""]
                            if media
                            else ["", "", ""]
                        )
                        writer.writerow([*common, *media_columns, *kept])
                    yield buf.getvalue()
                    buf.seek(0)
                    buf.truncate(0)

            encoded_filename = quote(filename)
            return StreamingResponse(
                iter_csv(),
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded_filename}"},
            )

        # Default: JSON export (export_html.iter_chat_json, shared with export-chat)
        filename = f"{safe_name}_export.json"

        encoded_filename = quote(filename)
        return StreamingResponse(
            export_html.iter_chat_json(deps.db, chat, window),
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded_filename}"},
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error exporting chat: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


def _html_export_response(
    chat: dict, safe_name: str, options: export_html.HtmlExportOptions, window: export_html.ExportWindow
) -> StreamingResponse:
    """The HTML export: a streamed ZIP, always an attachment, never an HTML document on this origin."""
    pieces = export_html.iter_chat_html_zip(
        deps.db,
        chat,
        options,
        window,
        media_root=deps._media_root,
        tz=export_html.export_timezone(deps.config.viewer_timezone),
        version=__version__,
    )

    async def stream():
        try:
            async for piece in pieces:
                yield piece
        except Exception as e:
            # The response is already under way: ending it here leaves a ZIP
            # with no central directory, which every unzip refuses, rather
            # than one that opens with a quietly short file.
            logger.error(f"Error exporting chat as HTML: {type(e).__name__}")
            raise

    encoded_filename = quote(f"{safe_name}_export.zip")
    return StreamingResponse(
        stream(),
        media_type="application/zip",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_filename}",
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/api/chats/{chat_id}/boundary")
async def get_boundary_message(
    chat_id: int,
    direction: str = Query("first", description="Jump direction: 'first' (oldest) or 'last' (newest)"),
    user: UserContext = Depends(require_auth),
):
    """Return the first or last message ID in a chat for jump-to navigation."""
    if direction not in ("first", "last"):
        raise HTTPException(status_code=400, detail="direction must be 'first' or 'last'")
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is not None and chat_id not in user_chat_ids:
        raise HTTPException(status_code=403, detail="Access denied")

    try:
        message_id = await deps.db.get_boundary_message_id(chat_id, direction)
        if message_id is None:
            raise HTTPException(status_code=404, detail="No messages found in this chat")
        return {"message_id": message_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching boundary message: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


# ---------------------------------------------------------------------------
# Media / Members / Density
# ---------------------------------------------------------------------------


@router.get("/api/chats/{chat_id}/media")
async def get_chat_media(
    chat_id: int,
    types: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    before_id: str = Query(default=""),
    user: UserContext = Depends(require_auth),
):
    """Get paginated media items for a chat's gallery, with optional type filtering.

    Ported from the base monolith gallery: returns one entry per media item
    (album-aware) with cursor pagination by media id. Adds ``thumb_url`` /
    ``media_url`` derived from the relative ``file_path`` and enforces a
    path-traversal guard before exposing any path to the client.
    """
    allowed = get_user_chat_ids(user)
    if allowed is not None and chat_id not in allowed:
        raise HTTPException(status_code=403, detail="Access denied")

    if not deps.db:
        raise HTTPException(status_code=503, detail="Database not available")

    media_types = [t.strip() for t in types.split(",") if t.strip()] or None

    try:
        result = await deps.db.get_media_paginated(
            chat_id,
            media_types=media_types,
            limit=limit,
            before_id=before_id or None,
        )
        for item in result["items"]:
            raw_file_path = item.get("file_path", "") or ""
            # Normalize whatever root the row was written under (current root,
            # a stale absolute root, or a "./"-relative legacy path) to a path
            # relative to the CURRENT media root. Also rejects traversal and
            # unanchored absolute paths (see normalize_media_path docstring).
            file_path = normalize_media_path(raw_file_path, deps._media_root)
            if file_path is None:
                item["thumb_url"] = None
                item.pop("file_path", None)
                continue

            parts = file_path.split("/", 1)
            if len(parts) == 2:
                folder, filename = parts
                ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
                if ext in THUMBNAIL_EXTENSIONS:
                    item["thumb_url"] = f"/media/thumb/320/{folder}/{filename}"
                else:
                    item["thumb_url"] = None
            else:
                item["thumb_url"] = None

            if user.no_download:
                item.pop("file_path", None)
            else:
                item["media_url"] = f"/media/{file_path}"

        return result
    except Exception as e:
        logger.error(f"Error fetching chat media: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/chats/{chat_id}/media/counts")
async def get_chat_media_counts(
    chat_id: int,
    user: UserContext = Depends(require_auth),
):
    """Get downloaded-media type counts for a chat (gallery tab badges)."""
    allowed = get_user_chat_ids(user)
    if allowed is not None and chat_id not in allowed:
        raise HTTPException(status_code=403, detail="Access denied")

    if not deps.db:
        raise HTTPException(status_code=503, detail="Database not available")

    try:
        counts = await deps.db.get_media_counts(chat_id)
        return counts
    except Exception as e:
        logger.error(f"Error fetching media counts: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/chats/{chat_id}/members")
async def get_chat_members(
    chat_id: int,
    user: UserContext = Depends(require_auth),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """Get unique senders in a chat with message counts."""
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is not None and chat_id not in user_chat_ids:
        raise HTTPException(status_code=403, detail="Access denied")

    try:
        members = await deps.db.get_chat_members(chat_id, limit=limit, offset=offset)
        return {"members": members}
    except Exception as e:
        logger.error(f"Error fetching chat members: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/api/chats/{chat_id}/density")
async def get_chat_density(
    chat_id: int,
    user: UserContext = Depends(require_auth),
    granularity: str = Query("week"),
    timezone: str | None = Query(None),
):
    """Get message count per time period for timeline/heatmap visualisation."""
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is not None and chat_id not in user_chat_ids:
        raise HTTPException(status_code=403, detail="Access denied")

    if granularity not in ("day", "week", "month"):
        raise HTTPException(status_code=400, detail="granularity must be day, week, or month")

    tz_str = timezone or deps.config.viewer_timezone or "UTC"

    try:
        density = await deps.db.get_message_density(chat_id, granularity=granularity, timezone=tz_str)
        return {"density": density, "granularity": granularity}
    except Exception as e:
        logger.error(f"Error fetching message density: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


# ---------------------------------------------------------------------------
# Push notification endpoints
# ---------------------------------------------------------------------------


@router.get("/api/push/config")
async def get_push_config():
    """Get push notification configuration (public, no auth)."""
    result = {
        "mode": deps.config.push_notifications,
        "enabled": deps.config.push_notifications == "full" and deps.push_manager is not None and deps.push_manager.is_enabled,
        "vapid_public_key": None,
    }

    if deps.push_manager and deps.push_manager.is_enabled:
        result["vapid_public_key"] = deps.push_manager.public_key

    return result


@router.post("/api/push/subscribe")
async def push_subscribe(request: Request, user: UserContext = Depends(require_auth)):
    """Subscribe to push notifications."""
    if not deps.push_manager or not deps.push_manager.is_enabled:
        raise HTTPException(status_code=400, detail="Push notifications not enabled. Set PUSH_NOTIFICATIONS=full")

    try:
        data = await request.json()

        endpoint = data.get("endpoint")
        keys = data.get("keys", {})
        p256dh = keys.get("p256dh")
        auth = keys.get("auth")
        chat_id = data.get("chat_id")

        if not endpoint or not p256dh or not auth:
            raise HTTPException(status_code=400, detail="Missing required subscription data")

        if chat_id:
            user_chat_ids = get_user_chat_ids(user)
            if user_chat_ids is not None and chat_id not in user_chat_ids:
                raise HTTPException(status_code=403, detail="Access denied to this chat")

        user_agent = request.headers.get("user-agent", "")[:500]
        user_chat_ids_list = get_user_chat_ids(user)

        success = await deps.push_manager.subscribe(
            endpoint=endpoint,
            p256dh=p256dh,
            auth=auth,
            chat_id=chat_id,
            user_agent=user_agent,
            username=user.username,
            allowed_chat_ids=list(user_chat_ids_list) if user_chat_ids_list is not None else None,
        )

        if success:
            return {"status": "subscribed", "chat_id": chat_id}
        else:
            raise HTTPException(status_code=500, detail="Failed to store subscription")

    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Push subscribe error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/api/push/unsubscribe")
async def push_unsubscribe(request: Request, user: UserContext = Depends(require_auth)):
    """Unsubscribe from push notifications."""
    if not deps.push_manager:
        raise HTTPException(status_code=400, detail="Push notifications not enabled")

    try:
        data = await request.json()
        endpoint = data.get("endpoint")

        if not endpoint:
            raise HTTPException(status_code=400, detail="Missing endpoint")

        success = await deps.push_manager.unsubscribe(endpoint)
        return {"status": "unsubscribed" if success else "not_found"}

    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Push unsubscribe error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/internal/push")
async def internal_push(request: Request):
    """Internal endpoint for SQLite real-time push notifications."""
    client_host = request.client.host if request.client else None

    allowed = False
    if client_host and (
        client_host in ("127.0.0.1", "localhost", "::1") or client_host.startswith(("172.", "10.", "192.168."))
    ):
        allowed = True

    if not allowed:
        logger.warning(f"Rejected /internal/push from non-private IP: {client_host}")
        raise HTTPException(status_code=403, detail="Forbidden")

    try:
        payload = await request.json()
        if deps.realtime_listener:
            await deps.realtime_listener.handle_http_push(payload)
        return {"status": "ok"}
    except Exception as e:
        logger.warning(f"Error handling internal push: {e}")
        return {"status": "error", "detail": "Internal push processing failed"}
