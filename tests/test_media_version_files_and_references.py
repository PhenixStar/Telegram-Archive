"""Earlier media (``media_versions``) counts in the file reference checks, and a hard delete
removes the files of both the current and the earlier media that no other row names."""

import os
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from src.db.adapter import DatabaseAdapter
from src.db.base import DatabaseManager
from src.db.models import Media, MediaVersion, Message
from src.web.thumbnails import cached_thumbnail_paths

CHAT = -1002
SENT = datetime(2026, 11, 2, 9, 0)
HASH = "a" * 64


@pytest.fixture
async def adapter(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'media.db'}")
    await manager.init()
    try:
        yield DatabaseAdapter(manager)
    finally:
        await manager.close()


@pytest.fixture
def media_root(tmp_path):
    root = tmp_path / "media"
    (root / str(CHAT)).mkdir(parents=True)
    (root / "_shared").mkdir()
    return root


def _file(path, data=b"bytes"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return str(path)


async def _message(adapter, message_id):
    await adapter.insert_message({"id": message_id, "chat_id": CHAT, "date": SENT, "text": "caption"})


async def _version(adapter, message_id, file_path, *, file_name="old.jpg", content_hash=None):
    async with adapter.db_manager.async_session_factory() as session:
        session.add(
            MediaVersion(
                chat_id=CHAT,
                message_id=message_id,
                media_id=f"{CHAT}_{message_id}_photo",
                type="photo",
                file_path=file_path,
                file_name=file_name,
                content_hash=content_hash,
                downloaded=1,
                date=SENT,
                captured_at=SENT,
            )
        )
        await session.commit()


async def _media(adapter, message_id, file_path, *, file_name="current.jpg", content_hash=None):
    await adapter.insert_media(
        {
            "id": f"{CHAT}_{message_id}_photo",
            "message_id": message_id,
            "chat_id": CHAT,
            "type": "photo",
            "file_name": file_name,
            "file_path": file_path,
            "downloaded": True,
        }
    )
    if content_hash:
        # insert_media does not write the hash; the dedup path stores it later.
        async with adapter.db_manager.async_session_factory() as session:
            await session.execute(
                update(Media).where(Media.id == f"{CHAT}_{message_id}_photo").values(content_hash=content_hash)
            )
            await session.commit()


async def _versions(adapter):
    async with adapter.db_manager.async_session_factory() as session:
        return list((await session.execute(select(MediaVersion))).scalars())


class TestReferenceChecksCountEarlierMedia:
    async def test_a_version_path_is_referenced(self, adapter):
        await _message(adapter, 1)
        await _version(adapter, 1, "/m/-1/old.jpg")
        assert await adapter.referenced_file_paths(["/m/-1/old.jpg", "/m/-1/none.jpg"]) == {"/m/-1/old.jpg"}

    async def test_a_version_counts_as_a_shared_blob_reference(self, adapter):
        await _message(adapter, 1)
        await _version(adapter, 1, "/m/-1/old.jpg", file_name="blob.jpg")
        await _version(adapter, 1, "/m/-1/other.jpg", file_name="other.jpg", content_hash=HASH)
        counts = await adapter.count_shared_blob_references([("blob.jpg", None), ("x.jpg", HASH), ("y.jpg", None)])
        assert counts == {"blob.jpg": 1, "x.jpg": 1}

    async def test_media_and_versions_add_up(self, adapter):
        await _message(adapter, 1)
        await _media(adapter, 1, "/m/-1/blob.jpg", file_name="blob.jpg")
        await _version(adapter, 1, "/m/-1/blob.jpg", file_name="blob.jpg")
        assert await adapter.count_shared_blob_references([("blob.jpg", None)]) == {"blob.jpg": 2}


class TestHardDeleteRemovesEarlierMediaFiles:
    async def test_the_files_of_a_deleted_message_versions_go_after_the_rows(self, adapter, media_root):
        old = _file(media_root / str(CHAT) / "old.jpg")
        current = _file(media_root / str(CHAT) / "current.jpg")
        await _message(adapter, 1)
        await _media(adapter, 1, current)
        await _version(adapter, 1, old)

        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))

        assert await _versions(adapter) == []
        assert not os.path.lexists(old)
        assert not os.path.lexists(current)

    async def test_a_relative_path_resolves_under_the_media_root(self, adapter, media_root):
        old = _file(media_root / str(CHAT) / "old.jpg")
        await _message(adapter, 1)
        await _version(adapter, 1, f"{CHAT}/old.jpg")

        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))

        assert not os.path.lexists(old)

    async def test_a_file_another_media_row_names_stays(self, adapter, media_root):
        shared = _file(media_root / str(CHAT) / "same.jpg")
        await _message(adapter, 1)
        await _message(adapter, 2)
        await _version(adapter, 1, shared)
        await _media(adapter, 2, f"{CHAT}/same.jpg")  # the same file, stored relative

        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))

        assert os.path.exists(shared)

    async def test_a_file_another_version_names_stays(self, adapter, media_root):
        shared = _file(media_root / str(CHAT) / "same.jpg")
        await _message(adapter, 1)
        await _message(adapter, 2)
        await _version(adapter, 1, shared)
        await _version(adapter, 2, shared)

        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))

        assert os.path.exists(shared)
        assert [v.message_id for v in await _versions(adapter)] == [2]

    async def test_a_link_goes_and_the_shared_blob_behind_it_stays(self, adapter, media_root):
        blob = _file(media_root / "_shared" / "blob.jpg")
        link = media_root / str(CHAT) / "old.jpg"
        os.symlink(blob, link)
        await _message(adapter, 1)
        await _version(adapter, 1, str(link))

        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))

        assert not os.path.lexists(link)
        assert os.path.exists(blob)

    async def test_a_shared_blob_another_row_holds_by_hash_stays(self, adapter, media_root):
        blob = _file(media_root / "_shared" / "blob.jpg")
        await _message(adapter, 1)
        await _message(adapter, 2)
        await _version(adapter, 1, blob, file_name="blob.jpg", content_hash=HASH)
        await _media(adapter, 2, f"{CHAT}/dupe.jpg", file_name="dupe.jpg", content_hash=HASH)

        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))

        assert os.path.exists(blob)

    async def test_nothing_is_removed_when_the_reference_check_fails(self, adapter, media_root):
        old = _file(media_root / str(CHAT) / "old.jpg")
        await _message(adapter, 1)
        await _version(adapter, 1, old)
        adapter.referenced_file_paths = AsyncMock(side_effect=RuntimeError("db"))

        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))

        assert await _versions(adapter) == []
        assert os.path.exists(old)

    async def test_a_missing_file_is_no_error(self, adapter, media_root):
        await _message(adapter, 1)
        await _version(adapter, 1, str(media_root / str(CHAT) / "gone.jpg"))
        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))
        assert await _versions(adapter) == []

    async def test_the_default_root_is_backup_path_media(self, adapter, tmp_path, monkeypatch):
        backup = tmp_path / "backup"
        old = _file(backup / "media" / str(CHAT) / "old.jpg")
        monkeypatch.setenv("BACKUP_PATH", str(backup))
        await _message(adapter, 1)
        await _version(adapter, 1, f"{CHAT}/old.jpg")

        await adapter.delete_message(CHAT, 1)

        assert not os.path.lexists(old)

    async def test_delete_by_id_in_any_chat_removes_them_too(self, adapter, media_root):
        old = _file(media_root / str(CHAT) / "old.jpg")
        await _message(adapter, 1)
        await _version(adapter, 1, old)

        assert await adapter.delete_message_by_id_any_chat(1, media_base_path=str(media_root)) is True

        assert await _versions(adapter) == []
        assert not os.path.lexists(old)


async def _media_rows(adapter):
    async with adapter.db_manager.async_session_factory() as session:
        return list((await session.execute(select(Media))).scalars())


async def _media_n(adapter, message_id, file_path, *, n, file_name="current.jpg", content_hash=None):
    """A second current-media row (distinct id) for the same message."""
    await adapter.insert_media(
        {
            "id": f"{CHAT}_{message_id}_doc{n}",
            "message_id": message_id,
            "chat_id": CHAT,
            "type": "document",
            "file_name": file_name,
            "file_path": file_path,
            "downloaded": True,
        }
    )
    if content_hash:
        async with adapter.db_manager.async_session_factory() as session:
            await session.execute(
                update(Media).where(Media.id == f"{CHAT}_{message_id}_doc{n}").values(content_hash=content_hash)
            )
            await session.commit()


class TestHardDeleteRemovesCurrentMediaFiles:
    async def test_the_current_file_goes_after_the_rows(self, adapter, media_root):
        current = _file(media_root / str(CHAT) / "current.jpg")
        await _message(adapter, 1)
        await _media(adapter, 1, current)

        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))

        assert await _media_rows(adapter) == []
        assert not os.path.lexists(current)

    async def test_a_relative_current_path_resolves_under_the_media_root(self, adapter, media_root):
        current = _file(media_root / str(CHAT) / "current.jpg")
        await _message(adapter, 1)
        await _media(adapter, 1, f"{CHAT}/current.jpg")

        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))

        assert not os.path.lexists(current)

    async def test_a_current_file_another_media_row_names_stays(self, adapter, media_root):
        same = _file(media_root / str(CHAT) / "same.jpg")
        await _message(adapter, 1)
        await _message(adapter, 2)
        await _media(adapter, 1, f"{CHAT}/same.jpg")  # relative here
        await _media(adapter, 2, same)  # absolute there

        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))

        assert os.path.exists(same)
        assert [m.message_id for m in await _media_rows(adapter)] == [2]

    async def test_a_current_file_another_version_names_stays(self, adapter, media_root):
        same = _file(media_root / str(CHAT) / "same.jpg")
        await _message(adapter, 1)
        await _message(adapter, 2)
        await _media(adapter, 1, same)
        await _version(adapter, 2, f"{CHAT}/same.jpg")

        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))

        assert os.path.exists(same)

    async def test_a_current_link_goes_and_the_shared_blob_behind_it_stays(self, adapter, media_root):
        blob = _file(media_root / "_shared" / "blob.jpg")
        link = media_root / str(CHAT) / "current.jpg"
        os.symlink(blob, link)
        await _message(adapter, 1)
        await _media(adapter, 1, str(link), file_name="blob.jpg", content_hash=HASH)

        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))

        assert not os.path.lexists(link)
        assert os.path.exists(blob)

    async def test_a_current_shared_blob_stays_while_a_row_matches_its_name(self, adapter, media_root):
        blob = _file(media_root / "_shared" / "blob.jpg")
        await _message(adapter, 1)
        await _message(adapter, 2)
        await _media(adapter, 1, blob, file_name="blob.jpg")
        await _media(adapter, 2, f"{CHAT}/blob.jpg", file_name="blob.jpg")

        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))

        assert os.path.exists(blob)

    async def test_a_current_shared_blob_stays_while_a_row_matches_its_hash(self, adapter, media_root):
        blob = _file(media_root / "_shared" / "blob.jpg")
        await _message(adapter, 1)
        await _message(adapter, 2)
        await _media(adapter, 1, blob, file_name="blob.jpg", content_hash=HASH)
        await _version(adapter, 2, f"{CHAT}/dupe.jpg", file_name="dupe.jpg", content_hash=HASH)

        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))

        assert os.path.exists(blob)

    async def test_an_unreferenced_current_shared_blob_goes(self, adapter, media_root):
        blob = _file(media_root / "_shared" / "blob.jpg")
        await _message(adapter, 1)
        await _media(adapter, 1, blob, file_name="blob.jpg", content_hash=HASH)

        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))

        assert not os.path.lexists(blob)

    @pytest.mark.parametrize("check", ["referenced_file_paths", "count_shared_blob_references"])
    async def test_nothing_is_removed_when_a_reference_check_fails(self, adapter, media_root, check):
        current = _file(media_root / str(CHAT) / "current.jpg")
        blob = _file(media_root / "_shared" / "blob.jpg")
        await _message(adapter, 1)
        await _media(adapter, 1, current)
        await _media_n(adapter, 1, blob, n=2, file_name="blob.jpg")
        setattr(adapter, check, AsyncMock(side_effect=RuntimeError("db")))

        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))

        assert await _media_rows(adapter) == []
        assert os.path.exists(current) and os.path.exists(blob)

    async def test_every_current_file_of_the_message_goes(self, adapter, media_root):
        first = _file(media_root / str(CHAT) / "current.jpg")
        second = _file(media_root / str(CHAT) / "doc.pdf")
        old = _file(media_root / str(CHAT) / "old.jpg")
        await _message(adapter, 1)
        await _media(adapter, 1, first)
        await _media_n(adapter, 1, second, n=2, file_name="doc.pdf")
        await _version(adapter, 1, old)

        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))

        assert not any(os.path.lexists(p) for p in (first, second, old))

    async def test_delete_by_id_in_any_chat_removes_the_current_file(self, adapter, media_root):
        current = _file(media_root / str(CHAT) / "current.jpg")
        await _message(adapter, 1)
        await _media(adapter, 1, current)

        assert await adapter.delete_message_by_id_any_chat(1, media_base_path=str(media_root)) is True

        assert await _media_rows(adapter) == []
        assert not os.path.lexists(current)

    async def test_soft_delete_keeps_rows_and_files(self, adapter, media_root):
        current = _file(media_root / str(CHAT) / "current.jpg")
        old = _file(media_root / str(CHAT) / "old.jpg")
        await _message(adapter, 1)
        await _media(adapter, 1, current)
        await _version(adapter, 1, old)

        await adapter.mark_message_deleted(CHAT, 1)

        assert os.path.exists(current) and os.path.exists(old)
        assert len(await _media_rows(adapter)) == 1 and len(await _versions(adapter)) == 1
        async with adapter.db_manager.async_session_factory() as session:
            assert (await session.execute(select(Message.is_deleted))).scalar_one() == 1


class TestHardDeleteRemovesCachedThumbnails:
    def _thumbs(self, media_root, relative):
        paths = cached_thumbnail_paths(media_root, relative)
        for path in paths:
            _file(path)
        return paths

    async def test_the_thumbnails_of_a_removed_file_go(self, adapter, media_root):
        current = _file(media_root / str(CHAT) / "current.jpg")
        thumbs = self._thumbs(media_root, f"{CHAT}/current.jpg")
        await _message(adapter, 1)
        await _media(adapter, 1, current)

        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))

        assert thumbs and not any(p.exists() for p in thumbs)

    async def test_the_thumbnails_of_a_file_that_stays_stay(self, adapter, media_root):
        same = _file(media_root / str(CHAT) / "same.jpg")
        thumbs = self._thumbs(media_root, f"{CHAT}/same.jpg")
        await _message(adapter, 1)
        await _message(adapter, 2)
        await _media(adapter, 1, same)
        await _media(adapter, 2, same)

        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))

        assert all(p.exists() for p in thumbs)

    async def test_a_removed_link_takes_its_thumbnails_and_the_blob_stays(self, adapter, media_root):
        blob = _file(media_root / "_shared" / "blob.jpg")
        link = media_root / str(CHAT) / "current.jpg"
        os.symlink(blob, link)
        thumbs = self._thumbs(media_root, f"{CHAT}/current.jpg")
        await _message(adapter, 1)
        await _message(adapter, 2)
        await _media(adapter, 1, str(link), file_name="blob.jpg")
        await _media(adapter, 2, f"{CHAT}/other.jpg", file_name="blob.jpg")

        await adapter.delete_message(CHAT, 1, media_base_path=str(media_root))

        assert not os.path.lexists(link) and os.path.exists(blob)
        assert not any(p.exists() for p in thumbs)


def test_cached_thumbnail_paths_cover_every_size_and_the_placeholder(tmp_path):
    paths = cached_thumbnail_paths(tmp_path, "-1002/photo.jpg")
    rel = sorted(str(p.relative_to(tmp_path)) for p in paths)
    # The shared 320 cache is keyed by the full name; the other tiers, and the
    # 200 and 400 entries written before the 320 size existed, by stem.
    assert rel == sorted(
        [
            *(f".thumbs/{size}/-1002/photo.webp" for size in (64, 200, 400, 800)),
            ".thumbs/320/-1002/photo.jpg.webp",
            ".thumbs/lqip/-1002/photo.b64",
        ]
    )


@pytest.mark.parametrize("relative", ["../../etc/passwd", "", "/"])
def test_cached_thumbnail_paths_never_leave_the_cache(tmp_path, relative):
    thumbs = (tmp_path / ".thumbs").resolve()
    assert all(p.resolve().is_relative_to(thumbs) for p in cached_thumbnail_paths(tmp_path, relative))
