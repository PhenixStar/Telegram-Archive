"""The 320px still of a video, stored right after the backup or listener downloads it.

The viewer serves photo and video thumbnails from one 320px WebP cache,
``{media_root}/.thumbs/320/{folder}/{filename}.webp`` (``src.web.thumbnails``).
For a downloaded video the still is stored at once, so the chat and the gallery
never wait on ffmpeg:

1. Telegram's own document thumbnail, the frame the sender's app chose. It is a
   small download and needs no decoding of the clip.
2. Failing that, a still ffmpeg takes from the clip's first frame.
3. Failing both, the viewer still makes one when it is first asked for.

Every step is best effort: a failure here never costs the download or the
message. Photos are not pre-generated; the viewer makes theirs on first view.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
from pathlib import Path

from telethon.tl.types import InputDocumentFileLocation, PhotoSize, PhotoSizeProgressive

from .media_integrity import _photo_size_bytes

logger = logging.getLogger(__name__)

# Media types whose file the viewer draws as a video still.
VIDEO_MEDIA_TYPES = frozenset({"video", "animation", "video_note"})
# A server thumbnail below this edge is too soft for a chat bubble.
_MIN_SERVER_THUMB_EDGE = 200
# A thumbnail is a few KB; a request that has not answered by now never will.
_SERVER_THUMB_TIMEOUT_SECONDS = 60.0


def _edge(thumb: object) -> int:
    return max(getattr(thumb, "w", 0) or 0, getattr(thumb, "h", 0) or 0)


def telegram_video_thumb(document: object) -> PhotoSize | PhotoSizeProgressive | None:
    """The largest usable server-side thumbnail of a video document, or None.

    Stripped and cached sizes are inline placeholders, and anything under
    200px is too soft, so neither counts.
    """
    candidates = [
        thumb
        for thumb in getattr(document, "thumbs", None) or []
        if isinstance(thumb, (PhotoSize, PhotoSizeProgressive)) and _edge(thumb) >= _MIN_SERVER_THUMB_EDGE
    ]
    return max(candidates, key=_edge) if candidates else None


def video_thumb_cache_path(source_path: str, media_root: str) -> Path | None:
    """The 320 cache file the viewer reads for the video stored at ``source_path``.

    ``source_path`` is the chat entry (``{media_root}/{chat}/{file}``), never the
    ``_shared`` blob it may link to: the viewer looks the still up by the chat
    folder. A path outside a folder of the media root has no cache file.
    """
    from .web.thumbnails import THUMBNAIL_SIZE, _is_video, _thumb_path

    source = Path(os.path.abspath(source_path))
    root = Path(os.path.abspath(media_root))
    try:
        relative = source.relative_to(root)
    except ValueError:
        return None
    folder = relative.parent.as_posix()
    if not folder or folder == "." or ".." in relative.parts or not _is_video(source.name):
        return None
    return _thumb_path(root, THUMBNAIL_SIZE, folder, source.name)


def _write_server_thumb(data: bytes, dest: Path) -> None:
    """Decode Telegram's JPEG/WebP thumbnail and write it as the 320 WebP, atomically."""
    from PIL import Image

    from .web.thumbnails import QUALITY_MAP, THUMBNAIL_SIZE, _exceeds_pixel_cap, _save_webp_atomic

    dest.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(io.BytesIO(data)) as img:
        if _exceeds_pixel_cap(img):
            raise ValueError("server thumbnail exceeds the pixel cap")
        img.load()
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGB")
        img.thumbnail((THUMBNAIL_SIZE, THUMBNAIL_SIZE), Image.LANCZOS)
        _save_webp_atomic(img, dest, QUALITY_MAP[THUMBNAIL_SIZE])


async def _download_server_thumb(client, message, document, thumb) -> bytes | None:
    if isinstance(thumb, PhotoSizeProgressive):
        # Telethon's document helper expects a scalar .size; a progressive size
        # carries byte offsets instead, the full size last.
        data = await client.download_file(
            InputDocumentFileLocation(
                id=document.id,
                access_hash=document.access_hash,
                file_reference=document.file_reference,
                thumb_size=thumb.type,
            ),
            file=bytes,
            file_size=_photo_size_bytes(thumb),
            dc_id=document.dc_id,
        )
    else:
        data = await client.download_media(message, file=bytes, thumb=thumb)
    return data if isinstance(data, bytes) and data else None


async def cache_telegram_video_thumb(client, message, source_path: str, media_root: str, media_type: str) -> bool:
    """Store Telegram's own thumbnail of a downloaded video as its 320 still.

    True when the still is in the cache afterwards (already there, or written
    now). A missing, too small, stripped or unreachable thumbnail is not an
    error: the caller falls back to an ffmpeg still. Cancellation propagates.
    """
    if media_type not in VIDEO_MEDIA_TYPES:
        return False
    try:
        document = getattr(getattr(message, "media", None), "document", None)
        if document is None:
            return False
        thumb = telegram_video_thumb(document)
        if thumb is None:
            return False
        dest = video_thumb_cache_path(source_path, media_root)
        if dest is None:
            return False
        if dest.exists():
            return True
        data = await asyncio.wait_for(
            _download_server_thumb(client, message, document, thumb), _SERVER_THUMB_TIMEOUT_SECONDS
        )
        if data is None:
            return False
        await asyncio.to_thread(_write_server_thumb, data, dest)
        return dest.exists()
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug("Telegram video thumbnail unavailable: %s", e.__class__.__name__)
        return False


def pre_generate_video_thumbnail(source_path: str, media_root: str) -> bool:
    """Make the 320 still of a downloaded video with ffmpeg, unless one is cached.

    Blocking (it may run ffmpeg for up to 15 s): call it in a thread. Returns
    whether the still is in the cache afterwards; never raises.
    """
    try:
        from .web.thumbnails import THUMBNAIL_SIZE, _generate_video_sync

        dest = video_thumb_cache_path(source_path, media_root)
        if dest is None:
            return False
        if dest.exists():
            return True
        if not os.path.exists(source_path):
            return False
        return _generate_video_sync(Path(source_path), dest, THUMBNAIL_SIZE)
    except Exception as e:
        logger.debug("Video still pre-generation failed: %s", e.__class__.__name__)
        return False


async def store_downloaded_video_thumbnail(
    client, message, source_path: str, media_root: str, media_type: str | None
) -> None:
    """Telegram's thumbnail first, then an ffmpeg still; never raises except on cancellation."""
    if media_type not in VIDEO_MEDIA_TYPES:
        return
    try:
        if await cache_telegram_video_thumb(client, message, source_path, media_root, media_type):
            return
        await asyncio.to_thread(pre_generate_video_thumbnail, source_path, media_root)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug("Video still not stored: %s", e.__class__.__name__)
