"""Earlier media (``media_versions``) counts in the file reference checks, and its files go with a hard delete."""

import os
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from src.db.adapter import DatabaseAdapter
from src.db.base import DatabaseManager
from src.db.models import Media, MediaVersion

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
        assert os.path.exists(current)  # only earlier media files are in scope here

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
