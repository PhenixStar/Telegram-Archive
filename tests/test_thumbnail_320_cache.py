"""Photos and video stills share one 320px WebP cache.

The 200 and 400 URL sizes are aliases for it, so existing clients keep working.
The cache written before the 320 size existed is never swept: a 400px video
still is downscaled into the 320 cache on first request when its stem names
no other media in the folder, and every other old entry is simply no longer
read. After a download the backup and the listener store Telegram's own
document thumbnail as the 320 still, falling back to an ffmpeg frame.
"""

import asyncio
import io
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from telethon import TelegramClient
from telethon.sessions import MemorySession
from telethon.tl import types

from src import downloaded_video_thumbnails as dvt
from src.export_html import video_poster
from src.web import thumbnails
from src.web.thumbnails import (
    ALLOWED_SIZES,
    THUMBNAIL_SIZE,
    _thumb_path,
    ensure_thumbnail,
    ensure_video_thumbnail,
    pregenerate_video_thumbnails,
)
from tests.test_short_download_and_unmounted_media import DECLARED, _document_message, _MediaRootCase, _writer

CHAT = "-1001"


def _image(path: Path, size=(400, 300), color="green", fmt=None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, fmt)
    return path


def _video(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fake video bytes")
    return path


def _legacy_still(media_root: Path, filename: str, color="red") -> Path:
    """A pre-320 400px still, keyed by stem as the old cache was."""
    legacy = _image(media_root / ".thumbs" / "400" / CHAT / f"{Path(filename).stem}.webp", (400, 225), color, "WEBP")
    # Written after the source, as a real cached still would be.
    later = os.stat(media_root / CHAT / filename).st_mtime + 10
    os.utime(legacy, (later, later))
    return legacy


def _fake_ffmpeg(calls: list):
    def generate(source, dest, size):
        calls.append(size)
        _image(dest, (size, 180), "blue", "WEBP")
        return True

    return generate


# --- Cache layout -------------------------------------------------------------------


class TestLayout:
    def test_320_is_keyed_by_the_full_name_and_aliases_are_accepted(self):
        assert THUMBNAIL_SIZE == 320
        assert {200, 320, 400} <= ALLOWED_SIZES
        assert _thumb_path(Path("/m"), 320, CHAT, "photo.jpg") == Path(f"/m/.thumbs/320/{CHAT}/photo.jpg.webp")
        assert _thumb_path(Path("/m"), 320, "a/b", "x.y.jpeg").name == "x.y.jpeg.webp"

    def test_other_tiers_and_the_pre_320_entries_stay_keyed_by_stem(self):
        for size in (64, 200, 400, 800):
            assert _thumb_path(Path("/m"), size, CHAT, "photo.jpg") == Path(f"/m/.thumbs/{size}/{CHAT}/photo.webp")

    def test_a_maximum_length_name_is_hashed_to_fit(self):
        name = _thumb_path(Path("/m"), 320, CHAT, "p" * 251 + ".png").name
        assert len(name) <= 255 and name.endswith(".webp")


# --- Photos ---------------------------------------------------------------------------


class TestPhotos:
    async def test_every_alias_size_serves_one_320_file(self, tmp_path):
        _image(tmp_path / CHAT / "photo.png", (900, 600))

        results = [await ensure_thumbnail(tmp_path, size, CHAT, "photo.png") for size in (200, 320, 400)]

        dest = _thumb_path(tmp_path, 320, CHAT, "photo.png").resolve()
        assert results == [dest, dest, dest]
        with Image.open(dest) as thumb:
            assert thumb.format == "WEBP" and max(thumb.size) == 320
        assert sorted(p.name for p in (tmp_path / ".thumbs").iterdir()) == ["320"]

    async def test_a_photo_and_a_video_with_one_stem_get_distinct_thumbnails(self, tmp_path):
        _image(tmp_path / CHAT / "clip.jpg")
        _video(tmp_path / CHAT / "clip.mp4")
        calls = []
        with (
            patch.object(thumbnails, "_generate_video_sync", _fake_ffmpeg(calls)),
            patch.object(thumbnails.shutil, "which", return_value="/usr/bin/ffmpeg"),
        ):
            photo = await ensure_thumbnail(tmp_path, 320, CHAT, "clip.jpg")
            video = await ensure_video_thumbnail(tmp_path, 320, CHAT, "clip.mp4")
        assert photo and video and photo != video
        with Image.open(photo) as image:
            assert image.getpixel((0, 0))[1] > 100  # green photo
        with Image.open(video) as image:
            assert image.getpixel((0, 0))[2] > 200  # blue still

    async def test_a_legacy_200_or_400_photo_entry_is_not_reused(self, tmp_path):
        """The old gallery size is too soft and a stem entry may be another file's: the source makes the 320."""
        _image(tmp_path / CHAT / "photo.png", (900, 600), "green")
        _image(tmp_path / ".thumbs" / "200" / CHAT / "photo.webp", (200, 150), "red", "WEBP")
        _image(tmp_path / ".thumbs" / "400" / CHAT / "photo.webp", (400, 300), "red", "WEBP")

        result = await ensure_thumbnail(tmp_path, 200, CHAT, "photo.png")

        with Image.open(result) as thumb:
            red, green, _ = thumb.convert("RGB").getpixel((0, 0))
        assert green > 100 and red < 100
        # The old entries are left exactly as they were.
        assert (tmp_path / ".thumbs" / "200" / CHAT / "photo.webp").exists()
        assert (tmp_path / ".thumbs" / "400" / CHAT / "photo.webp").exists()

    async def test_the_64_and_800_tiers_are_unchanged(self, tmp_path):
        _image(tmp_path / CHAT / "photo.png", (900, 600))
        assert (
            await ensure_thumbnail(tmp_path, 64, CHAT, "photo.png")
            == _thumb_path(tmp_path, 64, CHAT, "photo.png").resolve()
        )
        assert (tmp_path / ".thumbs" / "64" / CHAT / "photo.webp").exists()

    async def test_traversal_and_unknown_sizes_are_refused(self, tmp_path):
        _image(tmp_path / CHAT / "photo.png")
        assert await ensure_thumbnail(tmp_path, 320, "../../etc", "passwd.jpg") is None
        assert await ensure_thumbnail(tmp_path, 321, CHAT, "photo.png") is None
        assert await ensure_video_thumbnail(tmp_path, 320, "../..", "clip.mp4") is None


# --- Video stills ---------------------------------------------------------------------


class TestVideoStills:
    async def test_a_legacy_400_still_migrates_to_320_without_ffmpeg(self, tmp_path):
        _video(tmp_path / CHAT / "clip.mp4")
        legacy = _legacy_still(tmp_path, "clip.mp4")
        original = legacy.read_bytes()

        with (
            patch.object(thumbnails, "_generate_video_sync") as ffmpeg,
            patch.object(thumbnails.shutil, "which", return_value=None),
        ):
            results = [await ensure_video_thumbnail(tmp_path, size, CHAT, "clip.mp4") for size in (400, 200, 320)]

        ffmpeg.assert_not_called()
        dest = _thumb_path(tmp_path, 320, CHAT, "clip.mp4").resolve()
        assert results == [dest, dest, dest]
        with Image.open(dest) as thumb:
            assert max(thumb.size) == 320
        assert legacy.read_bytes() == original  # the old entry stays untouched

    async def test_an_ambiguous_stem_is_not_trusted(self, tmp_path):
        """With clip.jpg beside clip.mp4, the old clip.webp may be the photo's: ffmpeg makes the still."""
        _video(tmp_path / CHAT / "clip.mp4")
        _image(tmp_path / CHAT / "clip.jpg")
        _legacy_still(tmp_path, "clip.mp4")
        calls = []
        with (
            patch.object(thumbnails, "_generate_video_sync", _fake_ffmpeg(calls)),
            patch.object(thumbnails.shutil, "which", return_value="/usr/bin/ffmpeg"),
        ):
            assert await ensure_video_thumbnail(tmp_path, 400, CHAT, "clip.mp4", generate=False) is None
            result = await ensure_video_thumbnail(tmp_path, 400, CHAT, "clip.mp4")
        assert calls == [320]
        with Image.open(result) as thumb:
            assert thumb.getpixel((0, 0))[2] > 200

    async def test_an_unreadable_folder_or_a_stale_entry_is_not_trusted(self, tmp_path):
        source = _video(tmp_path / CHAT / "clip.mp4")
        legacy = _legacy_still(tmp_path, "clip.mp4")
        with patch.object(thumbnails.os, "scandir", side_effect=PermissionError):
            assert await ensure_video_thumbnail(tmp_path, 320, CHAT, "clip.mp4", generate=False) is None
        # The clip changed after its still was cached.
        newer = legacy.stat().st_mtime + 10
        os.utime(source, (newer, newer))
        assert await ensure_video_thumbnail(tmp_path, 320, CHAT, "clip.mp4", generate=False) is None

    async def test_without_generation_the_legacy_still_is_read_as_is(self, tmp_path):
        _video(tmp_path / CHAT / "clip.mp4")
        legacy = _legacy_still(tmp_path, "clip.mp4")

        assert await ensure_video_thumbnail(tmp_path, 320, CHAT, "clip.mp4", generate=False) == legacy.resolve()
        assert not (tmp_path / ".thumbs" / "320").exists()

    async def test_without_ffmpeg_and_no_cache_there_is_no_still(self, tmp_path):
        _video(tmp_path / CHAT / "clip.mp4")
        with patch.object(thumbnails.shutil, "which", return_value=None):
            assert await ensure_video_thumbnail(tmp_path, 320, CHAT, "clip.mp4") is None


class TestPostBackupScan:
    async def test_a_video_with_a_pre_320_still_is_left_for_its_first_view(self, tmp_path):
        _video(tmp_path / CHAT / "old.mp4")
        _legacy_still(tmp_path, "old.mp4")
        _video(tmp_path / CHAT / "new.mp4")
        handled = []

        async def fake_ensure(media_root, size, folder, filename):
            handled.append((size, folder, filename))
            return Path("/made")

        with (
            patch.object(thumbnails.shutil, "which", return_value="/usr/bin/ffmpeg"),
            patch.object(thumbnails, "ensure_video_thumbnail", fake_ensure),
        ):
            assert await pregenerate_video_thumbnails(tmp_path) == 1
        assert handled == [(320, CHAT, "new.mp4")]


# --- HTML export ----------------------------------------------------------------------


class TestExportPoster:
    async def test_a_cached_320_still_is_the_poster(self, tmp_path):
        _video(tmp_path / CHAT / "clip.mp4")
        cached = _image(_thumb_path(tmp_path, 320, CHAT, "clip.mp4"), (320, 180), "blue", "WEBP")
        later = os.stat(tmp_path / CHAT / "clip.mp4").st_mtime + 10
        os.utime(cached, (later, later))
        media = {"file_path": f"{CHAT}/clip.mp4"}
        assert await video_poster(media, tmp_path, may_generate=False) == cached.resolve()

    async def test_a_legacy_still_survives_an_exhausted_budget(self, tmp_path):
        _video(tmp_path / CHAT / "clip.mp4")
        legacy = _legacy_still(tmp_path, "clip.mp4")
        media = {"file_path": f"{CHAT}/clip.mp4"}
        assert await video_poster(media, tmp_path, may_generate=False) == legacy.resolve()
        assert not (tmp_path / ".thumbs" / "320").exists()


# --- The thumbnail route keeps its ACL for every alias -------------------------------------


@pytest.fixture
def thumb_client(tmp_path, monkeypatch):
    """The media router on its own app, so other tests' module reloads cannot cross it."""
    from fastapi import FastAPI

    from src.web import routes_media

    monkeypatch.setattr(routes_media.deps, "_media_root", tmp_path)
    monkeypatch.setattr(routes_media.deps, "config", SimpleNamespace(display_chat_ids=None))
    app = FastAPI()
    app.include_router(routes_media.router)

    def set_user(user):
        app.dependency_overrides[routes_media.require_auth] = lambda: user

    yield TestClient(app, raise_server_exceptions=False), set_user, routes_media.UserContext


class TestThumbnailRoute:
    @pytest.mark.parametrize("filename", ["photo.jpg", "clip.mp4"])
    def test_every_size_alias_serves_the_320_file(self, thumb_client, tmp_path, filename):
        client, set_user, UserContext = thumb_client
        set_user(UserContext(username="m", role="master"))
        (tmp_path / CHAT).mkdir()
        if filename.endswith(".mp4"):
            _video(tmp_path / CHAT / filename)
        else:
            _image(tmp_path / CHAT / filename)
        cached = _image(_thumb_path(tmp_path, 320, CHAT, filename), (320, 180), "blue", "WEBP")
        later = os.stat(tmp_path / CHAT / filename).st_mtime + 10
        os.utime(cached, (later, later))

        for size in (200, 400, 320):
            response = client.get(f"/media/thumb/{size}/{CHAT}/{filename}")
            assert response.status_code == 200, (size, response.text)
            assert response.content == cached.read_bytes()
        assert sorted(p.name for p in (tmp_path / ".thumbs").iterdir()) == ["320"]
        assert client.get(f"/media/thumb/321/{CHAT}/{filename}").status_code == 404

    @pytest.mark.parametrize("size", [200, 320, 400])
    def test_a_restricted_viewer_keeps_its_acl_on_every_alias(self, thumb_client, tmp_path, size):
        client, set_user, UserContext = thumb_client
        set_user(UserContext(username="token", role="viewer", allowed_chat_ids={-1001}))
        with patch.object(thumbnails, "ensure_thumbnail", AsyncMock(return_value=None)) as ensure:
            assert client.get(f"/media/thumb/{size}/_shared/ab/blob.jpg").status_code == 403
            assert client.get(f"/media/thumb/{size}/-1002/photo.jpg").status_code == 403
            assert client.get(f"/media/thumb/{size}/{CHAT}/%2e%2e/-1002/photo.jpg").status_code == 403
            assert client.get(f"/media/thumb/{size}/{CHAT}/photo.jpg").status_code == 404
        # Only the allowed request ever reached the cache.
        assert [c.args[1:] for c in ensure.await_args_list] == [(size, CHAT, "photo.jpg")]


# --- Stored right after a download ----------------------------------------------------------


def _jpeg(width=640, height=360, mode="RGB") -> bytes:
    buffer = io.BytesIO()
    Image.new(mode, (width, height), "red").save(buffer, "JPEG")
    return buffer.getvalue()


def _photo_size(width, height):
    return types.PhotoSize("x", width, height, 1000)


class _FakeClient:
    def __init__(self, data):
        self.data = data
        self.calls = 0

    async def download_media(self, message, file=None, thumb=None):
        self.calls += 1
        return self.data


def _video_message():
    return SimpleNamespace(media=SimpleNamespace(document=SimpleNamespace(thumbs=[_photo_size(320, 180)])))


class TestServerThumb:
    def test_the_largest_usable_server_thumb_is_picked(self):
        document = SimpleNamespace(
            thumbs=[
                types.PhotoStrippedSize("s", b"placeholder"),
                _photo_size(90, 90),
                _photo_size(320, 180),
                _photo_size(240, 240),
            ]
        )
        assert dvt.telegram_video_thumb(document).w == 320
        assert dvt.telegram_video_thumb(SimpleNamespace(thumbs=[_photo_size(90, 90)])) is None

    @pytest.mark.parametrize("mode", ["RGB", "L"])
    async def test_the_server_thumb_is_written_at_320(self, tmp_path, mode):
        source = _video(tmp_path / CHAT / "video.mp4")

        ok = await dvt.cache_telegram_video_thumb(
            _FakeClient(_jpeg(mode=mode)), _video_message(), str(source), str(tmp_path), "video"
        )

        assert ok is True
        with Image.open(_thumb_path(tmp_path, 320, CHAT, "video.mp4")) as image:
            assert (image.format, image.mode, image.size) == ("WEBP", "RGB", (320, 180))

    async def test_a_progressive_document_thumb_downloads_by_location(self, tmp_path):
        source = tmp_path / CHAT / "video.mp4"
        thumb = types.PhotoSizeProgressive("x", 320, 180, [800, 1400])
        document = types.Document(1, 2, b"fixture", datetime(2026, 1, 1), "video/mp4", 10000, 3, [], thumbs=[thumb])
        message = types.Message(id=1, peer_id=types.PeerUser(1), media=types.MessageMediaDocument(document=document))
        client = TelegramClient(MemorySession(), 1, "fixture")
        with patch.object(client, "_download_file", new=AsyncMock(return_value=_jpeg(320, 180))) as download:
            assert await dvt.cache_telegram_video_thumb(client, message, str(source), str(tmp_path), "video")
        location = download.await_args.args[0]
        assert (location.id, location.thumb_size) == (document.id, thumb.type)
        assert download.await_args.kwargs["file_size"] == 1400
        assert download.await_args.kwargs["dc_id"] == document.dc_id

    async def test_no_data_or_a_failed_write_leaves_no_file(self, tmp_path):
        source = _video(tmp_path / CHAT / "video.mp4")
        assert not await dvt.cache_telegram_video_thumb(
            _FakeClient(None), _video_message(), str(source), str(tmp_path), "video"
        )

        jpeg = _jpeg()

        def fail_save(_image, path, *_args, **_kwargs):
            Path(path).write_bytes(b"partial")
            raise OSError("disk full")

        with patch.object(Image.Image, "save", autospec=True, side_effect=fail_save):
            assert not await dvt.cache_telegram_video_thumb(
                _FakeClient(jpeg), _video_message(), str(source), str(tmp_path), "video"
            )
        assert list((tmp_path / ".thumbs" / "320" / CHAT).iterdir()) == []
        assert source.read_bytes() == b"fake video bytes"

    async def test_cancellation_propagates(self, tmp_path):
        source = _video(tmp_path / CHAT / "video.mp4")
        client = SimpleNamespace(download_media=AsyncMock(side_effect=asyncio.CancelledError))
        with pytest.raises(asyncio.CancelledError):
            await dvt.store_downloaded_video_thumbnail(client, _video_message(), str(source), str(tmp_path), "video")
        assert not (tmp_path / ".thumbs").exists()

    @pytest.mark.parametrize(
        ("relative", "media_type"),
        [
            ("video.mp4", "video"),
            ("../outside/video.mp4", "video"),
            (f"{CHAT}/doc.pdf", "video"),
            (f"{CHAT}/v.mp4", "photo"),
        ],
    )
    async def test_only_a_video_in_a_media_folder_is_stored(self, tmp_path, relative, media_type):
        media_root = tmp_path / "media"
        client = _FakeClient(_jpeg())
        source = str(media_root / relative)
        assert not await dvt.cache_telegram_video_thumb(client, _video_message(), source, str(media_root), media_type)
        assert client.calls == 0
        assert not (media_root / ".thumbs").exists()

    async def test_a_cached_still_is_reused_without_a_download(self, tmp_path):
        source = _video(tmp_path / CHAT / "video.mp4")
        cached = _image(_thumb_path(tmp_path, 320, CHAT, "video.mp4"), (320, 180), "green", "WEBP")
        original = cached.read_bytes()
        client = _FakeClient(_jpeg())
        assert await dvt.cache_telegram_video_thumb(client, _video_message(), str(source), str(tmp_path), "video")
        assert client.calls == 0 and cached.read_bytes() == original


class TestFfmpegFallback:
    async def test_ffmpeg_makes_the_still_when_telegram_has_none(self, tmp_path):
        source = _video(tmp_path / CHAT / "video.mp4")
        calls = []
        with patch.object(thumbnails, "_generate_video_sync", _fake_ffmpeg(calls)):
            await dvt.store_downloaded_video_thumbnail(
                _FakeClient(None), _video_message(), str(source), str(tmp_path), "video"
            )
        assert calls == [320]
        assert _thumb_path(tmp_path, 320, CHAT, "video.mp4").exists()

    async def test_no_ffmpeg_run_when_the_server_thumb_was_stored(self, tmp_path):
        source = _video(tmp_path / CHAT / "video.mp4")
        with patch.object(thumbnails, "_generate_video_sync") as ffmpeg:
            await dvt.store_downloaded_video_thumbnail(
                _FakeClient(_jpeg()), _video_message(), str(source), str(tmp_path), "video"
            )
        ffmpeg.assert_not_called()

    async def test_errors_never_reach_the_caller(self, tmp_path):
        source = _video(tmp_path / CHAT / "video.mp4")
        with (
            patch.object(dvt, "cache_telegram_video_thumb", AsyncMock(side_effect=OSError)),
            patch.object(dvt, "pre_generate_video_thumbnail", MagicMock(side_effect=OSError)),
        ):
            await dvt.store_downloaded_video_thumbnail(None, None, str(source), str(tmp_path), "video")
        with patch.object(thumbnails, "_generate_video_sync", side_effect=RuntimeError):
            assert dvt.pre_generate_video_thumbnail(str(source), str(tmp_path)) is False


class TestDownloadHooks(_MediaRootCase):
    """The backup and the listener hand the chat entry to the hook; its failures never cost the download."""

    async def test_the_backup_stores_the_still_of_its_chat_entry(self):
        backup = self._backup()
        backup._fetch_media_bytes = _writer(DECLARED)
        message = _document_message()
        hook = AsyncMock()

        with patch("src.backup_media.store_downloaded_video_thumbnail", hook):
            result = await backup._process_media(message, 200)

        entry = os.path.join(self.media_path, "200", "777.mp4")
        hook.assert_awaited_once_with(backup.client, message, entry, self.media_path, "video")
        self.assertTrue(result["downloaded"])

    async def test_a_failing_still_never_costs_the_backup_download(self):
        backup = self._backup()
        backup._fetch_media_bytes = _writer(DECLARED)
        with (
            patch.object(dvt, "cache_telegram_video_thumb", AsyncMock(side_effect=OSError)),
            patch.object(dvt, "pre_generate_video_thumbnail", MagicMock(side_effect=OSError)),
        ):
            result = await backup._process_media(_document_message(), 200)
        self.assertTrue(result["downloaded"])
        self.assertEqual(result["file_size"], DECLARED)

    async def test_the_listener_stores_the_still_of_its_chat_entry(self):
        from src.listener import TelegramListener

        listener = TelegramListener.__new__(TelegramListener)
        listener.config = MagicMock()
        listener.config.media_path = self.media_path
        listener.config.deduplicate_media = False
        listener.config.get_max_media_size_bytes = MagicMock(return_value=100 * 1024 * 1024)
        listener.config.download_document_mime_types = set()
        listener.client = AsyncMock()

        async def download(message, path, *args, **kwargs):
            with open(path, "wb") as f:
                f.write(b"v" * DECLARED)
            return path

        listener.client.download_media = AsyncMock(side_effect=download)
        listener.db = AsyncMock()
        listener._get_media_type = MagicMock(return_value="video")
        listener._get_media_filename = MagicMock(return_value="777.mp4")
        message = _document_message()
        hook = AsyncMock()

        with patch("src.listener.store_downloaded_video_thumbnail", hook):
            result = await listener._download_media(message, 200)

        entry = os.path.join(self.media_path, "200", "777.mp4")
        hook.assert_awaited_once_with(listener.client, message, entry, self.media_path, "video")
        self.assertEqual(result[1], "777.mp4")
