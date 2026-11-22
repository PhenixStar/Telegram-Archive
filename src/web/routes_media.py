"""Media serving, thumbnail, LQIP, root page, and permalink routes."""

import mimetypes
import re
import time
from pathlib import Path as FilePath
from urllib.parse import quote

from fastapi import APIRouter, Cookie, Depends, HTTPException, Path, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from ..db.adapter_media import CUSTOM_EMOJI_DIR, CUSTOM_EMOJI_FILE_RE, custom_emoji_document_id
from ..message_utils import is_map_preview_name, normalize_media_path
from . import dependencies as deps
from .dependencies import (
    AUTH_COOKIE_NAME,
    AUTH_ENABLED,
    AUTH_SESSION_SECONDS,
    UserContext,
    _resolve_session,
    get_user_chat_ids,
    require_auth,
)

router = APIRouter()

templates_dir = FilePath(__file__).parent / "templates"
static_dir = FilePath(__file__).parent / "static"


@router.get("/sw.js")
async def serve_service_worker():
    """Serve the service worker from root path with proper headers."""
    sw_path = static_dir / "sw.js"
    if not sw_path.exists():
        raise HTTPException(status_code=404, detail="Service worker not found")

    return FileResponse(sw_path, media_type="application/javascript", headers={"Service-Worker-Allowed": "/"})


def _checked_media_request_path(path: str) -> str:
    """Reject a request path with a ".." segment or a leading "/", before anything else runs.

    The ASGI server percent-decodes the URL before routing, so ``%2e%2e``
    reaches a ``{folder:path}`` route as a real ``..`` segment. The ACL below
    keys off the path's first component, and the eventual file read
    (``_validate_traversal``) only checks that the RESOLVED path stays inside
    the media root, not which chat folder it lands in — so an encoded ``..``
    used to let the ACL see one (often unparseable, so silently skipped)
    folder while the resolve()-based containment check happily served a
    different, real chat's folder that was never authorized. Checking first,
    on the exact string both the ACL and the file lookup then use unchanged,
    closes that gap.
    """
    if path.startswith("/") or ".." in path.split("/"):
        raise HTTPException(status_code=403, detail="Access denied")
    return path


def _enforce_restricted_chat_acl(path: str, user: UserContext) -> None:
    """Apply the per-chat ACL to the path's own first component.

    Avatars stay available for UI chrome for every account. For a RESTRICTED
    account (``get_user_chat_ids`` returns a set, i.e. a share-token or
    chat-limited viewer), any other folder that fails to parse as a chat id —
    including ``_shared/...``, the dedup store that holds blobs pooled across
    every chat — is now DENIED outright instead of silently passed through:
    only a real chat id can ever be proven to be on the allow-list, so a
    folder that isn't one can never be proven safe for a restricted account.
    """
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is None:
        return  # master, or a viewer with no chat restriction

    folder = path.split("/", 1)[0]
    if folder == "avatars":
        return
    try:
        media_chat_id = int(folder)
    except ValueError:
        raise HTTPException(status_code=403, detail="Access denied")
    if media_chat_id not in user_chat_ids:
        raise HTTPException(status_code=403, detail="Access denied")


@router.get("/media/thumb/{size}/{folder:path}/{filename}")
async def serve_thumbnail(
    size: int, folder: str, filename: str,
    request: Request,
    user: UserContext = Depends(require_auth),
):
    """Serve on-demand generated thumbnails with auth and path traversal protection."""
    if not deps._media_root:
        raise HTTPException(status_code=404, detail="Media directory not configured")

    # Traversal check FIRST, then the ACL on the checked path's resolved first
    # component — the ACL must authorize the exact string the file lookup
    # below uses, or the two can disagree (see _checked_media_request_path).
    requested = _checked_media_request_path(f"{folder}/{filename}")
    _enforce_restricted_chat_acl(requested, user)

    from .thumbnails import _is_video, ensure_thumbnail, ensure_video_thumbnail

    thumb_path = await ensure_thumbnail(deps._media_root, size, folder, filename)
    if not thumb_path and _is_video(filename):
        thumb_path = await ensure_video_thumbnail(deps._media_root, size, folder, filename)

    if not thumb_path:
        raise HTTPException(status_code=404, detail="Thumbnail not available")

    return FileResponse(
        thumb_path,
        media_type="image/webp",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@router.get("/api/lqip/{folder:path}/{filename}")
async def serve_lqip(folder: str, filename: str, user: UserContext = Depends(require_auth)):
    """Return a tiny base64 blur placeholder for progressive image loading."""
    if not deps._media_root:
        return JSONResponse({"blur": None})

    # Same order as the thumbnail route: traversal check first, then the ACL on
    # the checked path, so the authorized string is the one that is read.
    requested = _checked_media_request_path(f"{folder}/{filename}")
    _enforce_restricted_chat_acl(requested, user)

    from .thumbnails import generate_lqip_base64

    try:
        blur = await generate_lqip_base64(deps._media_root, folder, filename)
    except Exception:
        blur = None

    return JSONResponse(
        {"blur": blur},
        headers={"Cache-Control": "public, max-age=86400"},
    )


# ========== Custom (premium) emoji ==========
#
# A file is named after its document id and never rewritten (src/custom_emoji.py),
# so a browser may keep it for a year. A document id is above 2**53, where a
# JSON number loses digits in a browser, so every id crosses as a decimal string.
CUSTOM_EMOJI_CACHE_CONTROL = "private, max-age=31536000, immutable"
CUSTOM_EMOJI_MAX_IDS = 100
CUSTOM_EMOJI_MAX_MESSAGES = 200
_DECIMAL_ID = re.compile(r"^\d{1,19}$")
_CUSTOM_EMOJI_KINDS = {"webp": "image", "webm": "webm", "tgs": "tgs"}
_CUSTOM_EMOJI_MEDIA_TYPES = {"webp": "image/webp", "webm": "video/webm", "tgs": "application/x-tgsticker"}


def _require_some_chat(user: UserContext) -> None:
    """403 unless the login may read at least one chat.

    A custom emoji is the same public sticker-set file for every chat, so it is
    not tied to one: any login that reads a chat may see it. No-download logins
    pass, as for avatars (UI chrome, not a file someone sent).
    """
    if get_user_chat_ids(user) == set():
        raise HTTPException(status_code=403, detail="No chat granted")


def _parse_ids(value: str, maximum: int, *, document: bool) -> list[int] | None:
    """1 to ``maximum`` comma-separated decimal ids, or None when any part is not one."""
    parts = value.split(",")
    if not 1 <= len(parts) <= maximum or any(_DECIMAL_ID.match(part) is None for part in parts):
        return None
    numbers = [int(part) for part in parts]
    if document and any(custom_emoji_document_id(number) is None for number in numbers):
        return None
    return numbers


def _custom_emoji_file(row: dict | None, document_id: int) -> str | None:
    """The stored file name of a downloaded row, when it is ``<this id>.<webp|tgs|webm>``."""
    if not row or not row.get("downloaded"):
        return None
    name = row.get("file_name")
    if not isinstance(name, str) or CUSTOM_EMOJI_FILE_RE.match(name) is None:
        return None
    return name if name.split(".", 1)[0] == str(document_id) else None


def _custom_emoji_info(rows: dict[int, dict]) -> dict[str, dict]:
    """``{"<id>": {kind, alt, text_color, ready}}`` of known rows; ``kind`` is null without a file."""
    answer: dict[str, dict] = {}
    for document_id, row in rows.items():
        name = _custom_emoji_file(row, document_id)
        kind = _CUSTOM_EMOJI_KINDS[name.rsplit(".", 1)[1]] if name else None
        answer[str(document_id)] = {
            "kind": kind,
            "alt": row.get("alt"),
            "text_color": bool(row.get("text_color")),
            "ready": kind is not None,
        }
    return answer


@router.get("/api/custom-emoji")
async def get_custom_emoji_info(ids: str = Query(...), user: UserContext = Depends(require_auth)):
    """What the viewer needs to draw custom emoji: ``{"<id>": {kind, alt, text_color, ready}}``.

    ``ids`` is 1 to 100 decimal document ids, comma separated. An id the
    archive does not know is left out.
    """
    _require_some_chat(user)
    numbers = _parse_ids(ids, CUSTOM_EMOJI_MAX_IDS, document=True)
    if numbers is None:
        raise HTTPException(status_code=400, detail=f"ids must be 1 to {CUSTOM_EMOJI_MAX_IDS} document ids")
    return _custom_emoji_info(await deps.db.get_custom_emoji(numbers))


@router.get("/api/chats/{chat_id}/custom-emoji")
async def get_message_custom_emoji(
    chat_id: int, message_ids: str = Query(...), user: UserContext = Depends(require_auth)
):
    """The custom emoji in some messages' text, with exact ids.

    ``{"messages": {"<message id>": {"<entity offset>": "<document id>"}},
    "emoji": {"<document id>": {kind, alt, text_color, ready}}}``. The
    messages API sends ``document_id`` as a JSON number, which a browser
    rounds; the viewer reads the exact id here by message and offset.
    """
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is not None and chat_id not in user_chat_ids:
        raise HTTPException(status_code=403, detail="Access denied")
    numbers = _parse_ids(message_ids, CUSTOM_EMOJI_MAX_MESSAGES, document=False)
    if numbers is None:
        raise HTTPException(
            status_code=400, detail=f"message_ids must be 1 to {CUSTOM_EMOJI_MAX_MESSAGES} message ids"
        )
    found = await deps.db.get_message_custom_emoji(chat_id, numbers)
    document_ids = {document_id for offsets in found.values() for document_id in offsets.values()}
    rows = await deps.db.get_custom_emoji(document_ids) if document_ids else {}
    return {
        "messages": {
            str(message_id): {str(offset): str(document_id) for offset, document_id in offsets.items()}
            for message_id, offsets in found.items()
        },
        "emoji": _custom_emoji_info(rows),
    }


@router.get("/media/emoji/{document_id}")
async def serve_custom_emoji(document_id: str, user: UserContext = Depends(require_auth)):
    """Serve the file of one downloaded custom emoji from ``<media>/_emoji``."""
    if not deps._media_root:
        raise HTTPException(status_code=404, detail="Media directory not configured")
    _require_some_chat(user)
    number = int(document_id) if _DECIMAL_ID.match(document_id) else None
    if number is None or custom_emoji_document_id(number) is None:
        raise HTTPException(status_code=404, detail="File not found")
    name = _custom_emoji_file((await deps.db.get_custom_emoji([number])).get(number), number)
    if name is None:
        raise HTTPException(status_code=404, detail="File not found")
    # The name is digits and an extension (checked above); the resolved path
    # must still stay inside the emoji folder, which also bounds a symlink.
    folder = (deps._media_root / CUSTOM_EMOJI_DIR).resolve()
    try:
        resolved = (folder / name).resolve(strict=True)
    except (OSError, ValueError):
        raise HTTPException(status_code=404, detail="File not found")
    if not resolved.is_relative_to(folder) or not resolved.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(
        resolved,
        media_type=_CUSTOM_EMOJI_MEDIA_TYPES[name.rsplit(".", 1)[1]],
        headers={"Cache-Control": CUSTOM_EMOJI_CACHE_CONTROL},
    )


@router.get("/media/{path:path}")
async def serve_media(path: str, download: int = Query(0), user: UserContext = Depends(require_auth)):
    """Serve media files with authentication, path traversal protection, and no_download enforcement."""
    if not deps._media_root:
        raise HTTPException(status_code=404, detail="Media directory not configured")

    if user.no_download and download:
        raise HTTPException(status_code=403, detail="Downloads disabled for this account")

    path = _checked_media_request_path(path)
    _enforce_restricted_chat_acl(path, user)

    candidate = deps._media_root / path
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, ValueError):
        raise HTTPException(status_code=404, detail="File not found")
    if not resolved.is_relative_to(deps._media_root):
        raise HTTPException(status_code=403, detail="Access denied")

    if not resolved.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    # Archived files come from any Telegram contact. Rendering an .html or .svg
    # inline would run its scripts on the viewer's own origin, so only media the
    # browser cannot execute is served inline; everything else downloads.
    content_type, _ = mimetypes.guess_type(resolved.name)
    if not _is_inline_safe(content_type):
        return FileResponse(resolved, filename=resolved.name, content_disposition_type="attachment")
    if is_map_preview_name(resolved.name):
        # A location's map picture is named by its point and never rewritten
        # (src/map_preview.py), so the browser may keep it; private, as every
        # file here sits behind the login.
        return FileResponse(resolved, headers={"Cache-Control": "private, max-age=31536000, immutable"})
    return FileResponse(resolved)


@router.get("/api/chats/{chat_id}/messages/{message_id}/media-versions/{number}")
async def serve_media_version(
    chat_id: int,
    message_id: int,
    number: int = Path(..., ge=1, le=999_999_999),
    download: int = Query(0),
    user: UserContext = Depends(require_auth),
):
    """Serve an earlier photo or file of a message, one a later edit replaced.

    ``number`` is the media's position among the message's earlier media
    (``get_message_versions`` numbers them, 1 for the first kept). The chat
    check comes first, the row lookup is bound to the chat and the message in
    SQL, and the stored path is resolved and contained in the media root like
    ``serve_media``. A login whose downloads are off may view it, not download it.
    """
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is not None and chat_id not in user_chat_ids:
        raise HTTPException(status_code=403, detail="Access denied")
    if user.no_download and download:
        raise HTTPException(status_code=403, detail="Downloads disabled for this account")
    if not deps._media_root:
        raise HTTPException(status_code=404, detail="Media directory not configured")

    row = await deps.db.get_media_version(chat_id, message_id, number)
    relative = normalize_media_path(row.get("file_path"), deps._media_root) if row and row.get("downloaded") else None
    if not relative:
        raise HTTPException(status_code=404, detail="File not found")
    try:
        resolved = (deps._media_root / relative).resolve(strict=True)
    except (OSError, ValueError):
        raise HTTPException(status_code=404, detail="File not found")
    if not resolved.is_relative_to(deps._media_root) or not resolved.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    content_type, _ = mimetypes.guess_type(resolved.name)
    if download or not _is_inline_safe(content_type):
        return FileResponse(resolved, filename=row.get("file_name") or resolved.name, content_disposition_type="attachment")
    return FileResponse(resolved, headers={"Cache-Control": "private, max-age=86400"})


def _is_inline_safe(content_type: str | None) -> bool:
    """True for media types a browser displays without executing script."""
    if not content_type:
        return False
    if content_type == "image/svg+xml":
        return False
    return content_type.startswith(("image/", "video/", "audio/")) or content_type == "application/pdf"


@router.get("/", response_class=HTMLResponse)
async def read_root():
    """Serve the main application page."""
    return FileResponse(
        templates_dir / "index.html",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@router.get("/chat/{chat_id}", response_class=HTMLResponse)
async def permalink_page(
    chat_id: int,
    request: Request,
    auth_cookie: str | None = Cookie(default=None, alias=AUTH_COOKIE_NAME),
):
    """Serve viewer page for permalink URLs. Auth + chat access check."""
    if AUTH_ENABLED:
        if not auth_cookie:
            redirect = f"/chat/{chat_id}"
            msg = request.query_params.get("msg", "")
            if msg:
                redirect += f"?msg={msg}"
            return HTMLResponse(
                status_code=302,
                headers={"Location": f"/?redirect={quote(redirect)}"},
            )
        session = await _resolve_session(auth_cookie)
        if not session or time.time() - session.created_at > AUTH_SESSION_SECONDS:
            redirect = f"/chat/{chat_id}"
            msg = request.query_params.get("msg", "")
            if msg:
                redirect += f"?msg={msg}"
            return HTMLResponse(
                status_code=302,
                headers={"Location": f"/?redirect={quote(redirect)}"},
            )
        user_chat_ids = get_user_chat_ids(
            UserContext(
                role=session.role,
                username=session.username,
                allowed_chat_ids=session.allowed_chat_ids,
                no_download=session.no_download,
            )
        )
        if user_chat_ids is not None and chat_id not in user_chat_ids:
            raise HTTPException(status_code=403, detail="Access denied")
    return FileResponse(
        templates_dir / "index.html",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )
