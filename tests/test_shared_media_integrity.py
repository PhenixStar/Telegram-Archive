"""A shared file something still uses is never lost, and a missing one is put back.

Covers the shared-media guarantees of ``message_utils`` (``place_copy``,
``broken_shared_link_target``, ``_link_chat_entry``, ``download_and_shard_media``)
and the sharding migration, which must repoint every link before a flat blob
goes.
"""

import asyncio
import errno
import os
import shutil
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.message_utils import (
    _link_chat_entry,
    broken_shared_link_target,
    download_and_shard_media,
    place_copy,
    shared_link_target,
)
from src.migrate_shared_media import _index_renamed_flat_links, _relink_chat_symlinks, migrate_shared_media

FILE = "5000000000000000001.jpg"
BYTES = b"archived photo bytes " * 16


def _source(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(BYTES)
    return str(source)


def _broken_link(media_root):
    """A chat link whose _shared entry is gone."""
    os.makedirs(os.path.join(media_root, "_shared"), exist_ok=True)
    folder = os.path.join(media_root, "-1")
    os.makedirs(folder, exist_ok=True)
    link = os.path.join(folder, FILE)
    os.symlink(os.path.join("..", "_shared", FILE), link)
    return link


class TestBrokenLinkDetection:
    def test_a_link_to_a_gone_shared_entry_is_broken(self, tmp_path):
        media = str(tmp_path)
        link = _broken_link(media)
        assert broken_shared_link_target(link, os.path.join(media, "_shared")) == os.path.join(media, "_shared", FILE)

    def test_a_live_entry_is_not_broken(self, tmp_path):
        media = str(tmp_path)
        link = _broken_link(media)
        (tmp_path / "_shared" / FILE).write_bytes(BYTES)
        assert broken_shared_link_target(link, os.path.join(media, "_shared")) is None

    def test_a_shared_entry_that_cannot_be_followed_is_trusted(self, tmp_path):
        """A git-annex pointer whose object is not mounted is present, not gone."""
        media = str(tmp_path)
        link = _broken_link(media)
        os.symlink("/nonexistent-annex/objects/x.jpg", os.path.join(media, "_shared", FILE))
        assert broken_shared_link_target(link, os.path.join(media, "_shared")) is None

    def test_a_link_into_another_store_is_not_ours(self, tmp_path):
        media = str(tmp_path)
        os.makedirs(os.path.join(media, "_shared"))
        folder = tmp_path / "-1"
        folder.mkdir()
        link = folder / FILE
        os.symlink("/nonexistent-annex/objects/x.jpg", link)
        assert shared_link_target(str(link), os.path.join(media, "_shared")) is None
        assert broken_shared_link_target(str(link), os.path.join(media, "_shared")) is None

    def test_a_regular_file_is_not_a_link(self, tmp_path):
        path = tmp_path / "f"
        path.write_bytes(b"x")
        assert shared_link_target(str(path), str(tmp_path)) is None


class TestPlaceCopy:
    def test_it_hardlinks_when_it_can(self, tmp_path):
        source = _source(tmp_path)
        dest = str(tmp_path / "out" / "dest.bin")
        place_copy(source, dest)
        assert os.stat(dest).st_ino == os.stat(source).st_ino

    def test_without_hardlinks_it_copies_under_a_private_name(self, tmp_path):
        source = _source(tmp_path)
        dest = str(tmp_path / "out" / "dest.bin")
        with patch("src.message_utils.os.link", side_effect=OSError(errno.EXDEV, "cross-device")):
            place_copy(source, dest)
        with open(dest, "rb") as f:
            assert f.read() == BYTES
        assert os.stat(dest).st_ino != os.stat(source).st_ino
        assert os.listdir(os.path.dirname(dest)) == ["dest.bin"]

    def test_it_never_replaces_an_existing_entry(self, tmp_path):
        source = _source(tmp_path)
        dest = tmp_path / "dest.bin"
        dest.write_bytes(b"kept")
        with pytest.raises(FileExistsError):
            place_copy(source, str(dest))
        assert dest.read_bytes() == b"kept"

    def test_a_destination_written_during_the_copy_is_not_replaced(self, tmp_path):
        source = _source(tmp_path)
        late = tmp_path / "late.bin"
        real_copy2 = shutil.copy2

        def copy_then_someone_writes_dest(src, dst):
            real_copy2(src, dst)
            late.write_bytes(b"other writer")

        with (
            patch("src.message_utils.os.link", side_effect=OSError(errno.EXDEV, "cross-device")),
            patch("src.message_utils.shutil.copy2", side_effect=copy_then_someone_writes_dest),
            pytest.raises(FileExistsError),
        ):
            place_copy(source, str(late))
        assert late.read_bytes() == b"other writer"
        assert not [n for n in os.listdir(tmp_path) if n.endswith(".part")]


class TestLinkChatEntry:
    def test_a_broken_link_restored_by_another_task_is_left_as_it_is(self, tmp_path):
        media = str(tmp_path)
        link = _broken_link(media)
        blob = _source(tmp_path)
        target = os.path.join(media, "_shared", FILE)
        with open(target, "wb") as f:
            f.write(b"restored first")
        _link_chat_entry(blob, os.path.dirname(link), link, target, MagicMock())
        with open(link, "rb") as f:
            assert f.read() == b"restored first"

    def test_a_broken_link_is_filled_in_place_and_the_link_text_is_kept(self, tmp_path):
        media = str(tmp_path)
        link = _broken_link(media)
        original = os.readlink(link)
        blob = _source(tmp_path)
        target = os.path.join(media, "_shared", FILE)
        _link_chat_entry(blob, os.path.dirname(link), link, target, MagicMock())
        assert os.readlink(link) == original
        with open(link, "rb") as f:
            assert f.read() == BYTES

    def test_an_entry_another_task_created_first_is_kept(self, tmp_path):
        blob = _source(tmp_path)
        chat = tmp_path / "-1"
        chat.mkdir()
        other = tmp_path / "other"
        other.write_bytes(b"theirs")
        os.symlink(str(other), chat / FILE)
        _link_chat_entry(blob, str(chat), str(chat / FILE), None, MagicMock())
        assert os.readlink(chat / FILE) == str(other)


class TestSymlinkFailureNeverMovesTheBlob:
    def test_another_chat_linking_the_new_blob_first_keeps_it(self, tmp_path):
        """A chat that linked the freshly published blob while another chat's
        own symlink failed must keep a working link: the failing chat gets a
        copy, the blob stays in _shared."""
        media = str(tmp_path)
        shared = os.path.join(media, "_shared")
        chat_a = os.path.join(media, "-1")
        chat_b = os.path.join(media, "-2")
        for folder in (shared, chat_a, chat_b):
            os.makedirs(folder)
        link_a = os.path.join(chat_a, FILE)
        real_symlink = os.symlink

        def symlink(src, dst, *args, **kwargs):
            if dst == os.path.join(chat_b, FILE):
                blob = os.path.normpath(os.path.join(chat_b, src))
                real_symlink(os.path.relpath(blob, chat_a), link_a)
                raise OSError(errno.EPERM, "Operation not permitted")
            return real_symlink(src, dst, *args, **kwargs)

        async def download(path):
            with open(path, "wb") as f:
                f.write(BYTES)
            return path

        db = AsyncMock()
        db.find_media_by_content_hash = AsyncMock(return_value=None)
        with patch("os.symlink", side_effect=symlink):
            asyncio.run(
                download_and_shard_media(db, download, shared, chat_b, FILE, os.path.join(chat_b, FILE), MagicMock())
            )

        with open(link_a, "rb") as f:
            assert f.read() == BYTES
        with open(os.path.join(chat_b, FILE), "rb") as f:
            assert f.read() == BYTES


class TestDownloadAndShardRestoresBrokenLinks:
    def test_a_broken_link_is_filled_by_a_new_download_under_its_own_name(self, tmp_path):
        media = str(tmp_path)
        link = _broken_link(media)
        original = os.readlink(link)
        shared = os.path.join(media, "_shared")

        async def download(path):
            with open(path, "wb") as f:
                f.write(BYTES)
            return path

        db = AsyncMock()
        db.find_media_by_content_hash = AsyncMock(return_value=None)
        asyncio.run(download_and_shard_media(db, download, shared, os.path.dirname(link), FILE, link, MagicMock()))

        assert os.readlink(link) == original
        with open(link, "rb") as f:
            assert f.read() == BYTES

    def test_a_broken_link_is_filled_from_a_copy_already_in_shared_without_a_download(self, tmp_path):
        media = str(tmp_path)
        shared = os.path.join(media, "_shared")
        os.makedirs(os.path.join(shared, "ab"))
        folder = os.path.join(media, "-1")
        os.makedirs(folder)
        link = os.path.join(folder, "legacy.jpg")
        os.symlink(os.path.join("..", "_shared", "legacy.jpg"), link)
        with open(os.path.join(shared, "ab", "legacy.jpg"), "wb") as f:
            f.write(BYTES)
        download = AsyncMock()

        asyncio.run(download_and_shard_media(MagicMock(), download, shared, folder, "legacy.jpg", link, MagicMock()))

        download.assert_not_awaited()
        with open(link, "rb") as f:
            assert f.read() == BYTES


class TestShardingMigrationKeepsEveryLink:
    def _flat_blob_with_links(self, tmp_path, names):
        media = str(tmp_path)
        shared = os.path.join(media, "_shared")
        os.makedirs(shared)
        with open(os.path.join(shared, "a.jpg"), "wb") as f:
            f.write(BYTES)
        chat = os.path.join(media, "-1")
        os.makedirs(chat)
        links = []
        for name in names:
            link = os.path.join(chat, name)
            os.symlink("../_shared/a.jpg", link)
            links.append(link)
        return media, shared, links

    def test_a_link_named_differently_from_its_flat_blob_is_relinked_before_the_blob_moves(self, tmp_path):
        """Content-hash dedup reused an existing blob for a duplicate under
        another name. The per-name probe never saw such links, so removing the
        flat blob left them pointing at nothing."""
        media, shared, links = self._flat_blob_with_links(tmp_path, ["a.jpg", "b.jpg"])

        assert migrate_shared_media(media) == 1

        for link in links:
            with open(link, "rb") as f:
                assert f.read() == BYTES
        assert not os.path.lexists(os.path.join(shared, "a.jpg"))

    def test_a_failed_relink_rolls_back_and_keeps_the_flat_blob(self, tmp_path):
        media, shared, links = self._flat_blob_with_links(tmp_path, ["a.jpg", "b.jpg"])
        before = [os.readlink(link) for link in links]
        real_symlink = os.symlink
        calls = {"n": 0}

        def flaky(src, dst, *args, **kwargs):
            if dst.endswith(".relink"):
                calls["n"] += 1
                if calls["n"] == 2:  # the second repoint; the first is rolled back
                    raise OSError(errno.EIO, "disk error")
            return real_symlink(src, dst, *args, **kwargs)

        with patch("os.symlink", side_effect=flaky):
            assert migrate_shared_media(media) == 0

        assert [os.readlink(link) for link in links] == before
        for link in links:
            with open(link, "rb") as f:
                assert f.read() == BYTES
        assert os.path.isfile(os.path.join(shared, "a.jpg"))
        assert not os.path.exists(os.path.join(shared, ".sharded"))

    def test_a_second_run_finishes_what_a_failed_one_left(self, tmp_path):
        media, shared, links = self._flat_blob_with_links(tmp_path, ["a.jpg", "b.jpg"])
        real_symlink = os.symlink

        def fail_relinks(src, dst, *args, **kwargs):
            if dst.endswith(".relink"):
                raise OSError(errno.EIO, "disk error")
            return real_symlink(src, dst, *args, **kwargs)

        with patch("os.symlink", side_effect=fail_relinks):
            assert migrate_shared_media(media) == 0
        assert migrate_shared_media(media) == 1
        for link in links:
            with open(link, "rb") as f:
                assert f.read() == BYTES

    def test_a_differing_file_in_the_bucket_never_gets_a_link_swapped_onto_it(self, tmp_path):
        media, shared, links = self._flat_blob_with_links(tmp_path, ["a.jpg"])
        import hashlib

        bucket = os.path.join(shared, hashlib.sha256(BYTES).hexdigest()[:2])
        os.makedirs(bucket)
        with open(os.path.join(bucket, "a.jpg"), "wb") as f:
            f.write(b"a different file")

        assert migrate_shared_media(media) == 0

        with open(links[0], "rb") as f:
            assert f.read() == BYTES
        assert os.path.isfile(os.path.join(shared, "a.jpg"))

    def test_the_renamed_link_index_skips_a_folder_it_cannot_read(self, tmp_path):
        assert _index_renamed_flat_links([str(tmp_path / "gone")]) == {}

    def test_relink_with_extra_links_repoints_a_renamed_link(self, tmp_path):
        media, shared, links = self._flat_blob_with_links(tmp_path, ["b.jpg"])
        new_target = os.path.join(shared, "ab", "a.jpg")
        os.makedirs(os.path.dirname(new_target))
        shutil.copy2(os.path.join(shared, "a.jpg"), new_target)
        _relink_chat_symlinks(media, shared, "a.jpg", new_target, [os.path.dirname(links[0])], extra_links=links)
        assert os.readlink(links[0]) == os.path.relpath(new_target, os.path.dirname(links[0]))
