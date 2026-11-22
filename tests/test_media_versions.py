"""An edit that replaces a message's photo or file keeps the old media as a version."""

from datetime import datetime

import pytest
from sqlalchemy import select

from src.db.adapter import DatabaseAdapter
from src.db.base import DatabaseManager
from src.db.models import Media, MediaVersion, MessageSnapshot, MessageVersion

CHAT = -1002
SENT = datetime(2026, 11, 2, 9, 0)
EDITED = datetime(2026, 11, 2, 10, 0)
OLD_FILE = "5123456789012345678"
NEW_FILE = "5987654321098765432"


@pytest.fixture
async def adapter(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'media.db'}")
    await manager.init()
    try:
        yield DatabaseAdapter(manager)
    finally:
        await manager.close()


async def _seed(
    adapter,
    message_id: int = 1,
    *,
    file_name: str | None = f"{OLD_FILE}.jpg",
    telegram_file_id=None,
    downloaded: bool = True,
):
    await adapter.insert_message({"id": message_id, "chat_id": CHAT, "date": SENT, "text": "caption"})
    await adapter.insert_media(
        {
            "id": f"{CHAT}_{message_id}_photo",
            "message_id": message_id,
            "chat_id": CHAT,
            "type": "photo",
            "file_name": file_name,
            "file_path": f"/media/{CHAT}/{file_name}" if file_name else None,
            "file_size": 100,
            "downloaded": downloaded,
            "telegram_file_id": telegram_file_id,
        }
    )


async def _rows(adapter, model, **where):
    async with adapter.db_manager.async_session_factory() as session:
        stmt = select(model)
        for key, value in where.items():
            stmt = stmt.where(getattr(model, key) == value)
        return list((await session.execute(stmt)).scalars())


async def _replace(adapter, message_id=1, *, file_id=NEW_FILE, media_type="photo", edit_date=EDITED, edit_hide=0):
    return await adapter.keep_replaced_media(
        CHAT, message_id, media_type, file_id, source="listener", edit_date=edit_date, edit_hide=edit_hide
    )


async def test_replaced_photo_is_kept_with_its_file_and_the_row_freed(adapter):
    await _seed(adapter)

    assert await _replace(adapter) is True

    [kept] = await _rows(adapter, MediaVersion)
    assert (kept.media_id, kept.telegram_file_id, kept.file_name) == (f"{CHAT}_1_photo", OLD_FILE, f"{OLD_FILE}.jpg")
    assert kept.downloaded == 1 and kept.file_size == 100
    assert (kept.date, kept.source) == (SENT, "listener")
    [current] = await _rows(adapter, Media)
    assert (current.id, current.telegram_file_id, current.downloaded, current.file_path) == (
        f"{CHAT}_1_photo",
        NEW_FILE,
        0,
        None,
    )
    # The caption shown beside the old photo is kept as the text version of that state.
    [text_version] = await _rows(adapter, MessageVersion)
    assert (text_version.text, text_version.date) == ("caption", SENT)


async def test_a_second_path_seeing_the_same_edit_replaces_nothing(adapter):
    await _seed(adapter)
    assert await _replace(adapter) is True
    assert await _replace(adapter) is False
    assert len(await _rows(adapter, MediaVersion)) == 1


@pytest.mark.parametrize(
    "edit_date, edit_hide",
    [(None, 0), (EDITED, 1), (datetime(2026, 11, 2, 8, 0), 0)],
    ids=["no-edit-date", "hidden-edit", "older-than-archived"],
)
async def test_a_read_with_no_visible_edit_replaces_nothing(adapter, edit_date, edit_hide):
    await _seed(adapter)
    if edit_date is not None and edit_date < EDITED:
        await adapter.update_message_text(CHAT, 1, "newer caption", EDITED)
    assert await _replace(adapter, edit_date=edit_date, edit_hide=edit_hide) is False
    assert await _rows(adapter, MediaVersion) == []


async def test_unknown_stored_file_is_never_replaced(adapter):
    await _seed(adapter, file_name="IMG_0001.jpg")
    assert await _replace(adapter) is False
    assert await _rows(adapter, MediaVersion) == []


async def test_same_file_is_no_replacement(adapter):
    await _seed(adapter)
    assert await _replace(adapter, file_id=OLD_FILE) is False


async def test_a_new_type_takes_the_id_the_writers_mint_for_it(adapter):
    await _seed(adapter)
    assert await _replace(adapter, media_type="video") is True
    [current] = await _rows(adapter, Media)
    assert (current.id, current.type) == (f"{CHAT}_1_video", "video")


async def test_new_file_is_written_into_the_freed_row(adapter):
    await _seed(adapter)
    await _replace(adapter)

    written = await adapter.insert_media(
        {
            "id": f"{CHAT}_1_photo",
            "message_id": 1,
            "chat_id": CHAT,
            "type": "photo",
            "file_name": f"{NEW_FILE}.jpg",
            "file_path": f"/media/{CHAT}/{NEW_FILE}.jpg",
            "downloaded": True,
            "telegram_file_id": NEW_FILE,
        }
    )

    assert written == f"{CHAT}_1_photo"
    [current] = await _rows(adapter, Media)
    assert (current.file_name, current.downloaded) == (f"{NEW_FILE}.jpg", 1)


async def test_a_late_download_of_the_old_file_never_lands_in_the_new_row(adapter):
    """A download started before the replacement fills the kept version, not the current media."""
    # The old file's download was still running when the edit replaced it.
    await _seed(adapter, file_name=None, telegram_file_id=OLD_FILE, downloaded=False)
    await _replace(adapter)

    written = await adapter.insert_media(
        {
            "id": f"{CHAT}_1_photo",
            "message_id": 1,
            "chat_id": CHAT,
            "type": "photo",
            "file_name": f"{OLD_FILE}.jpg",
            "file_path": f"/media/{CHAT}/{OLD_FILE}.jpg",
            "downloaded": True,
            "telegram_file_id": OLD_FILE,
        }
    )

    assert written is None
    [current] = await _rows(adapter, Media)
    assert (current.telegram_file_id, current.downloaded) == (NEW_FILE, 0)
    [kept] = await _rows(adapter, MediaVersion)
    assert (kept.downloaded, kept.file_name) == (1, f"{OLD_FILE}.jpg")


def _download(file_id=NEW_FILE, **extra):
    return {
        "id": f"{CHAT}_1_photo",
        "message_id": 1,
        "chat_id": CHAT,
        "type": "photo",
        "file_name": f"{file_id}.jpg",
        "file_path": f"/media/{CHAT}/{file_id}.jpg",
        "downloaded": True,
        "telegram_file_id": file_id,
        **extra,
    }


async def test_a_refused_replacement_of_a_recorded_file_is_superseded(adapter):
    """A hidden edit after a missed replacement: the caller is told not to download."""
    await _seed(adapter, telegram_file_id=OLD_FILE)

    outcome = await adapter.reconcile_replaced_media(
        CHAT, 1, "photo", NEW_FILE, source="backup", edit_date=EDITED, edit_hide=1
    )

    assert outcome == "superseded"
    assert await _rows(adapter, MediaVersion) == []
    [current] = await _rows(adapter, Media)
    assert current.telegram_file_id == OLD_FILE


async def test_a_file_id_guessed_from_a_name_never_makes_media_superseded(adapter):
    await _seed(adapter)  # the id is only in the old file name
    outcome = await adapter.reconcile_replaced_media(
        CHAT, 1, "photo", NEW_FILE, source="backup", edit_date=EDITED, edit_hide=1
    )
    assert outcome is None


async def test_reconcile_reports_a_replacement(adapter):
    await _seed(adapter, telegram_file_id=OLD_FILE)
    outcome = await adapter.reconcile_replaced_media(
        CHAT, 1, "photo", NEW_FILE, source="backup", edit_date=EDITED, edit_hide=0
    )
    assert outcome == "replaced"


async def test_the_current_file_is_never_recorded_as_an_earlier_version(adapter):
    """The row records a stale file and no version of the downloaded one exists: nothing is kept."""
    await _seed(adapter, telegram_file_id=OLD_FILE)

    written = await adapter.insert_media(_download(version_source="backup", version_date=EDITED))

    assert written is None
    assert await _rows(adapter, MediaVersion) == []
    [current] = await _rows(adapter, Media)
    assert (current.telegram_file_id, current.file_name) == (OLD_FILE, f"{OLD_FILE}.jpg")


async def test_a_download_under_another_id_is_refused_when_the_message_records_another_file(adapter):
    await _seed(adapter, telegram_file_id=OLD_FILE)

    written = await adapter.insert_media(_download(id=f"{CHAT}_1_video", type="video"))

    assert written is None
    assert await _rows(adapter, MediaVersion) == []
    assert [row.id for row in await _rows(adapter, Media)] == [f"{CHAT}_1_photo"]


async def test_a_guessed_file_id_never_keeps_a_download_out(adapter):
    """A legacy row with the id only in its file name takes the download (it would wait for good)."""
    await _seed(adapter)

    assert await adapter.insert_media(_download()) == f"{CHAT}_1_photo"
    [current] = await _rows(adapter, Media)
    assert (current.telegram_file_id, current.file_name) == (NEW_FILE, f"{NEW_FILE}.jpg")
    assert await _rows(adapter, MediaVersion) == []


async def test_a_version_that_has_its_file_keeps_it(adapter):
    await _seed(adapter, telegram_file_id=OLD_FILE)
    await _replace(adapter)

    written = await adapter.insert_media(_download(OLD_FILE, file_path="/elsewhere/old.jpg"))

    assert written is None
    [kept] = await _rows(adapter, MediaVersion)
    assert kept.file_path == f"/media/{CHAT}/{OLD_FILE}.jpg"


async def test_writer_without_a_file_id_keeps_the_stored_one(adapter):
    await _seed(adapter, telegram_file_id=OLD_FILE)
    await adapter.insert_media({"id": f"{CHAT}_1_photo", "message_id": 1, "chat_id": CHAT, "type": "photo"})
    [current] = await _rows(adapter, Media)
    assert current.telegram_file_id == OLD_FILE


async def test_edit_history_lists_the_earlier_media_on_its_version(adapter):
    await _seed(adapter)
    await _replace(adapter)
    await adapter.update_message_text(CHAT, 1, "caption", EDITED, media_changed=True, source="listener")

    versions = await adapter.get_message_versions(CHAT, 1)

    [version] = versions
    assert version["text"] == "caption"
    assert version["source"] == "listener"
    [media] = version["media"]
    assert (media["number"], media["type"], media["downloaded"]) == (1, "photo", True)
    kept = await adapter.get_media_version(CHAT, 1, 1)
    assert kept["file_path"] == f"/media/{CHAT}/{OLD_FILE}.jpg"
    assert await adapter.get_media_version(CHAT, 1, 2) is None
    assert await adapter.get_media_version(CHAT + 1, 1, 1) is None
    assert await adapter.get_media_version(CHAT, 1, 0) is None


async def test_earlier_media_without_a_text_version_is_listed_on_its_own(adapter):
    await _seed(adapter)
    await _replace(adapter)
    async with adapter.db_manager.async_session_factory() as session:
        await session.execute(MessageVersion.__table__.delete())
        await session.commit()

    [version] = await adapter.get_message_versions(CHAT, 1)

    assert version["media_only"] is True and version["text"] is None


async def test_deleting_a_message_or_its_chat_deletes_its_earlier_media(adapter):
    await _seed(adapter, 1)
    await _seed(adapter, 2)
    await _replace(adapter, 1)
    await _replace(adapter, 2)

    await adapter.delete_message(CHAT, 1)
    assert [row.message_id for row in await _rows(adapter, MediaVersion)] == [2]

    records = await adapter.get_media_for_chat(CHAT)
    assert [record for record in records if record.get("version")][0]["file_path"].endswith(f"{OLD_FILE}.jpg")
    await adapter.delete_media_for_chat(CHAT)
    assert await _rows(adapter, MediaVersion) == []


async def test_delete_chat_edit_history_removes_versions_and_snapshots(adapter):
    await _seed(adapter)
    await _replace(adapter)
    async with adapter.db_manager.async_session_factory() as session:
        session.add(MessageSnapshot(chat_id=CHAT, message_id=1, kind="poll", payload="{}", observed_at=SENT))
        await session.commit()

    await adapter.delete_chat_edit_history(CHAT)

    assert await _rows(adapter, MediaVersion) == []
    assert await _rows(adapter, MessageSnapshot) == []
