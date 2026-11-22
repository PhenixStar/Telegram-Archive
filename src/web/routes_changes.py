"""Tag search (#hashtag/$cashtag click-through) and the what-changed feed.

Both routes are read-only discovery surfaces layered on data the archive
already keeps: message text (tag search) and ``messages.is_deleted``,
``message_versions``, ``media_versions`` and ``reaction_history`` (the
change feed). Neither widens what a viewer can see —
both filter through ``get_user_chat_ids``, the same entitlement every other
chat-scoped route in this viewer uses.
"""

import re
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse

from ..db.adapter_changes import decode_changes_cursor
from . import dependencies as deps
from .dependencies import UserContext, get_user_chat_ids, logger, require_auth

router = APIRouter()

# A tag is a #hashtag (word chars, at least one non-digit — Telegram excludes
# pure numbers) or a $CASHTAG (1-8 uppercase latin letters, the official
# shape used by Telegram's own clients).
_TAG_PATTERN = re.compile(r"^#(?!\d+$)\w{1,64}$|^\$[A-Z]{1,8}$")


@router.get("/api/tags/{tag}")
async def search_tag(
    tag: str,
    user: UserContext = Depends(require_auth),
    scope: str = Query("all", pattern="^(chat|mine|all)$"),
    chat_id: int | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """Messages using a #hashtag or $cashtag, newest first — the tag view.

    Mirrors the official Telegram clients' tag tabs, mapped onto an archive:
    ``scope=chat`` is This Chat (requires ``chat_id``, entitlement-checked the
    same way every other ``/api/chats/{chat_id}/...`` route is), ``scope=mine``
    is My Messages (the archive's outgoing side), ``scope=all`` is the whole
    entitled archive. A restricted viewer's search is filtered in SQL via
    ``get_user_chat_ids``, so this route can never widen what a viewer sees.
    """
    if not _TAG_PATTERN.match(tag):
        raise HTTPException(status_code=400, detail="Not a recognizable #hashtag or $cashtag")

    allowed_chat_ids = get_user_chat_ids(user)
    kwargs: dict = {"allowed_chat_ids": allowed_chat_ids, "limit": limit, "offset": offset}
    if scope == "chat":
        if chat_id is None:
            raise HTTPException(status_code=400, detail="scope=chat requires chat_id")
        if allowed_chat_ids is not None and chat_id not in allowed_chat_ids:
            raise HTTPException(status_code=403, detail="Access denied")
        kwargs["chat_id"] = chat_id
    elif scope == "mine":
        kwargs["outgoing_only"] = True

    try:
        payload = await deps.db.search_messages_by_tag(tag, **kwargs)
    except Exception as e:
        # Type name only: the exception text can echo statement parameters —
        # the tag itself and the viewer's chat-scope ids.
        logger.error(f"Error searching tag: {type(e).__name__}")
        raise HTTPException(status_code=500, detail="Internal server error")
    payload["tag"] = tag
    return payload


def _parse_changes_bound(value: str, param: str) -> datetime:
    """ISO bound to naive UTC. A tz-aware value converts, never relabels."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid {param} date. Use ISO 8601.") from None
    if parsed.tzinfo:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


@router.get("/api/changes")
async def get_recent_changes(
    user: UserContext = Depends(require_auth),
    since: str | None = Query(None),
    before: str | None = Query(None),
    cursor: str | None = Query(None, max_length=512),
    limit: int = Query(50, ge=1, le=200),
    chat_id: int | None = Query(None),
    reactions: bool = Query(False),
):
    """What changed: deletions, edits, replaced media and (opt-in) reactions taken back.

    Newest first. ``since`` bounds the window's start (inclusive). ``cursor``
    pages older: pass the response's ``next_cursor`` back and the next page
    starts right after the last row, so a walk lists every row exactly once,
    however many share one timestamp. ``before`` is the older date-only
    bound, still honoured (and ``next_before`` still sent) for clients
    written before ``cursor``; it skips rows sharing the date it names.
    ``chat_id`` narrows the feed to one chat, checked against the viewer's
    entitlement like every ``/api/chats/{chat_id}/...`` route (403 when it is
    outside it). ``reactions=true`` adds the reactions taken back. The
    entitlement is the same ``get_user_chat_ids`` scope every chat-scoped
    route uses, so a restricted viewer's feed only ever lists their chats.
    """
    parsed_since = _parse_changes_bound(since, "since") if since else None
    parsed_before = _parse_changes_bound(before, "before") if before else None
    parsed_cursor = None
    if cursor is not None:
        try:
            parsed_cursor = decode_changes_cursor(cursor)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid cursor. Pass next_cursor back as it came.") from None
    allowed_chat_ids = get_user_chat_ids(user)
    if chat_id is not None and allowed_chat_ids is not None and chat_id not in allowed_chat_ids:
        raise HTTPException(status_code=403, detail="Access denied")
    try:
        changes = await deps.db.get_recent_changes(
            since=parsed_since,
            before=parsed_before,
            cursor=parsed_cursor,
            limit=limit,
            allowed_chat_ids=allowed_chat_ids,
            chat_id=chat_id,
            with_reactions=reactions,
        )
        full_page = len(changes) == limit
        return JSONResponse(
            {
                "changes": changes,
                "next_cursor": changes[-1]["cursor"] if full_page else None,
                "next_before": changes[-1]["date"] if full_page else None,
            },
            headers={"Cache-Control": "private, no-store"},
        )
    except HTTPException:
        raise
    except Exception as e:
        # Counts/type only — feed rows carry chat titles and message text.
        logger.error(f"Error building the changes feed: {type(e).__name__}")
        raise HTTPException(status_code=500, detail="Internal server error")
