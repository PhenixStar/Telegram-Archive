"""Tests for the video thumbnail lane (src/web/thumbnails.py).

A clip's still comes from ffmpeg, and the lane has no byte gate: ffmpeg reads
the container's index and the frames it decodes, never the whole file, so a
300 MB clip whose index (moov) sits after its data, as Telegram delivers them,
still gets a thumbnail. A gate at the image lane's limit answered 404 for every
larger video, so the chat drew no still for any big clip and the video row
looked empty until the lightbox was opened.
"""

import asyncio
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.web.thumbnails import (
    _generate_video_sync,
    _is_video,
    ensure_video_thumbnail,
)

HAS_FFMPEG = shutil.which("ffmpeg")


def _moov_last_clip(path: Path, pad: int) -> None:
    """Write a real H.264 clip laid out ftyp, mdat, moov, its mdat grown by
    ``pad`` bytes of hole after the samples. The samples keep their offsets, so
    the clip still plays, and the file is ``pad`` bytes larger without using
    the disk."""
    small = path.with_suffix(".small.mp4")
    build = subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=duration=2:size=64x64:rate=10", str(small)],
        capture_output=True,
        timeout=30,
    )
    assert build.returncode == 0, build.stderr.decode()[-300:]
    data = small.read_bytes()
    boxes, at = [], 0
    while at < len(data):
        size, kind = struct.unpack(">I4s", data[at : at + 8])
        boxes.append((kind, data[at : at + size]))
        at += size
    assert [k for k, _ in boxes][-2:] == [b"mdat", b"moov"], [k for k, _ in boxes]
    with path.open("wb") as out:
        for kind, box in boxes:
            if kind == b"mdat":
                out.write(struct.pack(">I4s", len(box) + pad, b"mdat") + box[8:])
                out.seek(pad, 1)
            else:
                out.write(box)


class TestIsVideo(unittest.TestCase):
    """The lane is chosen by the file's extension."""

    def test_known_video_extensions(self):
        for name in ("clip.mp4", "clip.MOV", "clip.webm", "clip.mkv", "clip.avi"):
            self.assertTrue(_is_video(name), name)

    def test_other_files_are_not_videos(self):
        for name in ("photo.jpg", "doc.pdf", "clip.mp4.txt"):
            self.assertFalse(_is_video(name), name)


class TestGenerateVideoSync(unittest.TestCase):
    """Test _generate_video_sync."""

    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg not installed")
    def test_large_clip_with_index_at_end_gets_a_still(self):
        """A 300 MB clip whose index (moov) sits after its data, as Telegram
        delivers them, still gets a thumbnail. A byte gate answered 404 for
        these, so the chat drew no still for any large video."""
        with tempfile.TemporaryDirectory() as tmpdir:
            source = Path(tmpdir) / "clip.mp4"
            _moov_last_clip(source, pad=300 * 1024 * 1024)
            self.assertGreater(source.stat().st_size, 300 * 1024 * 1024)
            dest = Path(tmpdir) / "out.webp"
            self.assertTrue(_generate_video_sync(source, dest, 200))
            self.assertTrue(dest.exists())

    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg not installed")
    def test_a_small_clip_gets_a_still(self):
        """The lane still works for an ordinary clip."""
        with tempfile.TemporaryDirectory() as tmpdir:
            source = Path(tmpdir) / "clip.mp4"
            _moov_last_clip(source, pad=0)
            dest = Path(tmpdir) / "out.webp"
            self.assertTrue(_generate_video_sync(source, dest, 200))
            self.assertTrue(dest.exists())


class TestEnsureVideoThumbnail(unittest.TestCase):
    """Test ensure_video_thumbnail, the lane the thumbnail route calls."""

    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg not installed")
    def test_a_large_clip_is_answered(self):
        """The size of the file does not change the answer: the lane answers
        with a path to the still."""
        with tempfile.TemporaryDirectory() as tmpdir:
            media_root = Path(tmpdir) / "media"
            (media_root / "35258041").mkdir(parents=True)
            source = media_root / "35258041" / "clip.mp4"
            _moov_last_clip(source, pad=300 * 1024 * 1024)
            thumb = asyncio.run(
                ensure_video_thumbnail(media_root, 200, "35258041", "clip.mp4")
            )
            self.assertIsNotNone(thumb)
            self.assertTrue(thumb.exists())
            self.assertEqual(thumb.suffix, ".webp")

    @patch("src.web.thumbnails.shutil.which", return_value=None)
    def test_without_ffmpeg_there_is_no_still(self, _mock):
        with tempfile.TemporaryDirectory() as tmpdir:
            media_root = Path(tmpdir) / "media"
            (media_root / "35258041").mkdir(parents=True)
            (media_root / "35258041" / "clip.mp4").write_bytes(b"not really a clip")
            thumb = asyncio.run(
                ensure_video_thumbnail(media_root, 200, "35258041", "clip.mp4")
            )
            self.assertIsNone(thumb)

    def test_a_missing_file_has_no_still(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            media_root = Path(tmpdir) / "media"
            (media_root / "35258041").mkdir(parents=True)
            thumb = asyncio.run(
                ensure_video_thumbnail(media_root, 200, "35258041", "clip.mp4")
            )
            self.assertIsNone(thumb)

    def test_a_size_outside_the_allowed_set_is_refused(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            media_root = Path(tmpdir) / "media"
            (media_root / "35258041").mkdir(parents=True)
            thumb = asyncio.run(
                ensure_video_thumbnail(media_root, 123, "35258041", "clip.mp4")
            )
            self.assertIsNone(thumb)
