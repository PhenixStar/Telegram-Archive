"""A video in the chat is a still, never a <video> that fetches its file.

A ``<video>`` in the chat asked for the clip's file as soon as the chat was
drawn. Over HTTP/1.1 a browser allows about six connections to one host, the
video responses held them, and the chat's photos and its request for older
messages queued behind them for good. The chat and its albums now draw the
clip's thumbnail instead, and the lightbox plays the file.

The template checks pin where each branch draws; the node checks run the real
helper block lifted out of the template, so they pin behaviour: the still's
URL, the fallback after a failed still, and the Missing placeholder when the
file itself is gone.
"""

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

INDEX_HTML = Path(__file__).resolve().parents[1] / "src" / "web" / "templates" / "index.html"
HTML = INDEX_HTML.read_text(encoding="utf-8")
NODE = shutil.which("node")

needs_node = pytest.mark.skipif(not NODE, reason="node is required to run the viewer helpers")

BLOCK_START = "                const getMediaUrl = (msg) => {"
BLOCK_END = "                // Image load handler for blur-up effect"


def _block() -> str:
    """The viewer helpers the stills are built from, lifted out of the template."""
    start = HTML.index(BLOCK_START)
    return HTML[start : HTML.index(BLOCK_END, start)]


def _branch(marker: str, length: int = 2500) -> str:
    """The template text that starts at ``marker``."""
    at = HTML.index(marker)
    return HTML[at : at + length]


def test_no_video_element_fetches_its_file_when_drawn():
    """Every <video> in the page either waits for an observer (data-src) or is
    the lightbox's player. One bound to the file's URL anywhere else fetches
    it as soon as it renders."""
    # Comments name the element in prose ("a <video>"); only markup counts.
    code = re.sub(r"<!--.*?-->", "", HTML, flags=re.S)
    code = re.sub(r"(?:^|\s)//[^\n]*", "", code, flags=re.M)
    eager = []
    for match in re.finditer(r"<video\b[^>]*>", code):
        tag = match.group(0)
        if "data-src" in tag or "lightboxMedia" in tag:
            continue
        eager.append(tag)
    assert eager == []
    assert '<source :src="getMediaUrl' not in HTML


def test_the_chat_video_draws_a_lazy_still():
    """The bubble asks for the still, not the file."""
    branch = _branch("<div v-else-if=\"msg.media?.type === 'video'\"", 4000)
    assert '<img v-if="!videoStillFailed(msg) && !videoFileMissing(msg)"' in branch
    assert ':src="videoStillUrl(msg)"' in branch
    assert 'loading="lazy"' in branch
    assert '@error="failVideoStill(msg)"' in branch
    # The play mark stays whether or not the still loads.
    assert 'd="M8 5v14l11-7z"' in branch
    # A file that is gone takes the Missing placeholder, as a failed <video> did.
    assert '<div v-else-if="videoFileMissing(msg)"' in branch
    assert "Media not found" in branch
    # A clip without a still keeps the tinted box and the play mark.
    assert '<div v-else class="rounded-lg max-h-64 w-full h-40 bg-gray-700"></div>' in branch


def test_the_album_video_draws_a_lazy_still_and_a_tile_without_one():
    branch = _branch("<img v-else-if=\"albumMsg.media?.type === 'video' && !videoStillFailed(albumMsg)", 2200)
    assert ':src="videoStillUrl(albumMsg)"' in branch
    assert 'loading="lazy"' in branch
    assert '@error="failVideoStill(albumMsg)"' in branch
    # No still: the tile keeps its tint, and a gone file takes the placeholder.
    assert '<div v-else-if="albumMsg.media?.type === \'video\'" class="w-full h-full bg-gray-700"></div>' in branch
    assert "videoFileMissing(albumMsg)" in branch


def test_the_lightbox_still_plays_the_file():
    """The still is only a picture: the lightbox is where the clip plays."""
    branch = _branch("<video v-else-if=\"lightboxMedia && isLightboxVideo(lightboxMedia)\"", 400)
    assert ':src="getMediaUrl(lightboxMedia)"' in branch
    assert "controls" in branch


PRELUDE = """
"use strict";
const assert = require('node:assert/strict');
const ref = value => ({ value });
const requests = [];
let status = 206;
let fail = false;
let cancelled = 0;
const fetch = async (url, init) => {
    requests.push([url, init?.headers?.Range]);
    if (fail) throw new TypeError('NetworkError');
    return { status, body: { cancel: async () => { cancelled++ } } };
};
"""


def _run(program: str) -> None:
    if not NODE:
        pytest.skip("node is required to run the viewer helpers")
    source = (
        PRELUDE
        + _block()
        + "\n(async () => {\n"
        + program
        + "\n})().catch(e => { console.error(e); process.exit(1) });"
    )
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "helpers.js"
        script.write_text(source, encoding="utf-8")
        result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr + "\n----\n" + source


def test_the_still_url_takes_the_thumbnail_lane():
    _run(
        """
        const msg = { media: { file_path: '/data/media/35258041/5_video.mp4' } };
        // 320 is the one size the server caches; 200 and 400 are its aliases.
        assert.equal(videoStillUrl(msg), '/media/thumb/320/35258041/5_video.mp4');
        assert.equal(getVideoThumbUrl(msg), '/media/thumb/320/35258041/5_video.mp4');
        assert.equal(videoStillUrl(msg, 800), '/media/thumb/800/35258041/5_video.mp4', 'an explicit size passes through');
        """
    )


def test_a_failed_still_keeps_the_play_mark_when_the_file_is_there():
    _run(
        """
        const msg = { media: { file_path: '/data/media/35258041/5_video.mp4' } };
        assert.equal(videoStillFailed(msg), false);
        await failVideoStill(msg);
        assert.equal(videoStillFailed(msg), true);
        assert.equal(videoFileMissing(msg), false);
        // One byte of the file, and the response is let go at once.
        assert.deepEqual(requests, [['/media/35258041/5_video.mp4', 'bytes=0-0']]);
        assert.equal(cancelled, 1);
        // A second error (the info panel's still) asks nothing more.
        await failVideoStill(msg);
        assert.equal(requests.length, 1);
        """
    )


def test_a_failed_still_of_a_gone_file_takes_the_missing_placeholder():
    _run(
        """
        status = 404;
        const msg = { media: { file_path: '/data/media/35258041/6_video.mp4' } };
        await failVideoStill(msg);
        assert.equal(videoFileMissing(msg), true);
        """
    )


def test_a_failed_still_offline_stays_a_play_mark():
    _run(
        """
        fail = true;
        const msg = { media: { file_path: '/data/media/35258041/7_video.mp4' } };
        await failVideoStill(msg);
        assert.equal(videoStillFailed(msg), true);
        assert.equal(videoFileMissing(msg), false);
        """
    )


def test_still_failures_are_kept_per_file():
    _run(
        """
        const a = { media: { file_path: '/data/media/35258041/8_video.mp4' } };
        const b = { media: { file_path: '/data/media/35258041/9_video.mp4' } };
        await failVideoStill(a);
        assert.equal(videoStillFailed(a), true);
        assert.equal(videoStillFailed(b), false);
        """
    )


def test_a_row_without_a_file_asks_nothing():
    _run(
        """
        const msg = { media: null };
        assert.equal(videoStillUrl(msg), '');
        await failVideoStill(msg);
        assert.equal(requests.length, 0);
        """
    )
