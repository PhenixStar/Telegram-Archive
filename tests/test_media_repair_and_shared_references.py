"""A media file another row still uses is never removed, and a missing one is put back.

Port of the database half of upstream #528: reference counting in the
adapter, "rows first, files second" removals, the media verification repair
pass and the ``check-media`` command (``src.media_integrity``).
"""

import hashlib
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from src import __main__ as cli
from src.db.adapter import DatabaseAdapter
from src.db.base import DatabaseManager
from src.db.models import Chat, Media
from src.media_integrity import (
    KEPT,
    MISSING,
    PLACEHOLDER,
    PRESENT,
    REFETCH,
    RESTORABLE,
    RESTORED,
    chat_folder_alternates,
    check_media,
    format_media_check,
    inspect_media_row,
    repair_media_row,
    resolve_stored_media_path,
)
from src.telegram_backup import TelegramBackup

FILE = "5000000000000000001.jpg"
BYTES = b"archived photo bytes " * 16
HASH = hashlib.sha256(BYTES).hexdigest()
CHAT = -1001234567890  # stored under the marked folder
LEGACY = "1234567890"  # the plain-id folder older releases used


@pytest.fixture
async def adapter(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'media.db'}")
    await manager.init()
    async with manager.async_session_factory() as session:
        session.add(Chat(id=CHAT, type="channel", title="c"))
        await session.commit()
    try:
        yield DatabaseAdapter(manager)
    finally:
        await manager.close()


@pytest.fixture
def media_root(tmp_path):
    root = tmp_path / "media"
    (root / "_shared").mkdir(parents=True)
    (root / str(CHAT)).mkdir()
    return str(root)


async def _add_media(db, media_id, path, *, chat_id=CHAT, file_name=FILE, content_hash=HASH, media_type="photo"):
    async with db.db_manager.async_session_factory() as session:
        session.add(
            Media(
                id=media_id,
                message_id=int(media_id.split("_")[-1]) if media_id.split("_")[-1].isdigit() else 1,
                chat_id=chat_id,
                type=media_type,
                file_name=file_name,
                file_path=path,
                file_size=len(BYTES),
                downloaded=1,
                content_hash=content_hash,
            )
        )
        await session.commit()


async def _media(db, media_id):
    async with db.db_manager.async_session_factory() as session:
        return (await session.execute(select(Media).where(Media.id == media_id))).scalar_one()


def _write(path):
    with open(path, "wb") as f:
        f.write(BYTES)


def _read(path):
    with open(path, "rb") as f:
        return f.read()


def _broken_link(media_root):
    """A chat link whose _shared entry is gone."""
    link = os.path.join(media_root, str(CHAT), FILE)
    os.symlink(os.path.join("..", "_shared", FILE), link)
    return link


def _legacy_copy(media_root):
    folder = os.path.join(media_root, LEGACY)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, FILE)
    _write(path)
    return path


class TestReferenceQueries:
    async def test_shared_blob_references_count_names_and_hashes(self, adapter, media_root):
        await _add_media(adapter, "a_1", "/x/a", content_hash=None)
        await _add_media(adapter, "b_2", "/x/b", file_name="other.jpg", content_hash=HASH)
        counts = await adapter.count_shared_blob_references([(FILE, HASH), ("nobody.jpg", "f" * 64), ("", None)])
        assert counts == {FILE: 2}
        assert await adapter.count_shared_blob_references([]) == {}

    async def test_referenced_file_paths_returns_the_named_subset(self, adapter):
        await _add_media(adapter, "a_1", "/m/-1/a.jpg")
        assert await adapter.referenced_file_paths(["/m/-1/a.jpg", "/m/-1/b.jpg", ""]) == {"/m/-1/a.jpg"}
        assert await adapter.referenced_file_paths([]) == set()

    async def test_rows_in_a_folder_count_by_chat_and_by_path_prefix(self, adapter):
        await _add_media(adapter, "a_1", "/m/-5/a.jpg", chat_id=-5)
        await _add_media(adapter, "b_2", "/m/7/b_%.jpg", chat_id=7)
        assert await adapter.count_media_rows_in_folder(-5, []) == 1
        assert await adapter.count_media_rows_in_folder(-9, ["/m/7/"]) == 1
        # LIKE wildcards in a prefix are literal.
        assert await adapter.count_media_rows_in_folder(-9, ["/m/_/"]) == 0

    async def test_paths_by_content_hash(self, adapter):
        await _add_media(adapter, "a_1", "/m/a")
        await _add_media(adapter, "b_2", None)
        assert await adapter.get_media_paths_by_content_hash(HASH) == ["/m/a"]
        assert await adapter.get_media_paths_by_content_hash("") == []

    async def test_mark_for_redownload_clears_the_path_unless_asked_to_keep_it(self, adapter):
        await _add_media(adapter, "a_1", "/m/a")
        await _add_media(adapter, "b_2", "/m/b")
        await adapter.mark_media_for_redownload("a_1")
        await adapter.mark_media_for_redownload("b_2", keep_path=True)
        a, b = await _media(adapter, "a_1"), await _media(adapter, "b_2")
        assert (a.downloaded, a.file_path) == (0, None)
        assert (b.downloaded, b.file_path) == (0, "/m/b")

    async def test_verification_rows_carry_the_hash_and_the_iterator_pages(self, adapter):
        for i in range(5):
            await _add_media(adapter, f"m_{i}", f"/m/{i}")
        assert (await adapter.get_media_for_verification())[0]["content_hash"] == HASH
        batches = [batch async for batch in adapter.iter_media_for_verification(batch_size=2)]
        assert [len(b) for b in batches] == [2, 2, 1]
        assert batches[0][0]["content_hash"] == HASH


class TestDeleteChatKeepsAFolderStillInUse:
    async def test_a_folder_another_row_still_names_is_kept(self, adapter, media_root):
        entry = os.path.join(media_root, str(CHAT), FILE)
        _write(entry)
        await _add_media(adapter, "own_1", entry)
        await _add_media(adapter, "legacy_2", entry, chat_id=-77)  # another id form names the same folder
        await adapter.delete_chat_and_related_data(CHAT, media_root)
        assert os.path.exists(entry)
        assert (await _media(adapter, "legacy_2")).file_path == entry

    async def test_a_folder_nothing_uses_is_removed_but_shared_files_stay(self, adapter, media_root):
        blob = os.path.join(media_root, "_shared", FILE)
        _write(blob)
        os.symlink(os.path.join("..", "_shared", FILE), os.path.join(media_root, str(CHAT), FILE))
        await _add_media(adapter, "own_1", os.path.join(media_root, str(CHAT), FILE))
        await adapter.delete_chat_and_related_data(CHAT, media_root)
        assert not os.path.exists(os.path.join(media_root, str(CHAT)))
        assert os.path.isfile(blob)

    async def test_an_unknown_count_keeps_the_folder(self, adapter, media_root):
        adapter.count_media_rows_in_folder = AsyncMock(side_effect=RuntimeError("db"))
        await adapter.delete_chat_and_related_data(CHAT, media_root)
        assert os.path.isdir(os.path.join(media_root, str(CHAT)))


class TestInspectAndRepair:
    async def test_a_broken_link_is_restored_from_the_legacy_folder_and_the_link_kept(self, adapter, media_root):
        link = _broken_link(media_root)
        _legacy_copy(media_root)
        row = {"id": "a_1", "type": "photo", "file_path": link, "file_name": FILE, "content_hash": HASH}
        inspection = inspect_media_row(row, media_root)
        assert inspection.state == RESTORABLE and inspection.broken_link
        assert await repair_media_row(adapter, row, media_root) == RESTORED
        assert os.path.islink(link) and _read(link) == BYTES

    async def test_a_missing_chat_entry_with_a_copy_in_shared_becomes_a_link(self, adapter, media_root):
        _write(os.path.join(media_root, "_shared", FILE))
        path = os.path.join(media_root, str(CHAT), FILE)
        row = {"id": "a_1", "type": "photo", "file_path": path, "file_name": FILE, "content_hash": HASH}
        assert await repair_media_row(adapter, row, media_root) == RESTORED
        assert os.path.islink(path) and _read(path) == BYTES

    async def test_another_row_with_the_same_hash_is_a_copy(self, adapter, media_root):
        twin = os.path.join(media_root, "-42", "renamed.jpg")
        os.makedirs(os.path.dirname(twin))
        _write(twin)
        await _add_media(adapter, "twin_1", twin, chat_id=-42, file_name="renamed.jpg")
        path = os.path.join(media_root, str(CHAT), FILE)
        row = {"id": "a_2", "type": "photo", "file_path": path, "file_name": FILE, "content_hash": HASH}
        assert await repair_media_row(adapter, row, media_root) == RESTORED
        assert _read(path) == BYTES

    async def test_with_no_copy_the_row_is_marked_and_keeps_its_path(self, adapter, media_root):
        link = _broken_link(media_root)
        await _add_media(adapter, "a_1", link)
        row = {"id": "a_1", "type": "photo", "file_path": link, "file_name": FILE, "content_hash": HASH}
        assert await repair_media_row(adapter, row, media_root, refetch=False) == MISSING
        assert await repair_media_row(adapter, row, media_root) == REFETCH
        media = await _media(adapter, "a_1")
        assert (media.downloaded, media.file_path) == (0, link)

    async def test_a_mark_that_fails_reports_missing(self, media_root):
        db = MagicMock()
        db.get_media_paths_by_content_hash = AsyncMock(side_effect=RuntimeError("x"))
        db.mark_media_for_redownload = AsyncMock(side_effect=RuntimeError("x"))
        row = {"id": "a_1", "type": "photo", "file_path": os.path.join(media_root, str(CHAT), FILE), "content_hash": HASH}
        assert await repair_media_row(db, row, media_root) == MISSING

    def test_present_kept_and_placeholder_states(self, media_root, tmp_path):
        present = os.path.join(media_root, str(CHAT), FILE)
        _write(present)
        assert inspect_media_row({"file_path": present}, media_root).state == PRESENT
        outside = os.path.join(media_root, str(CHAT), "annex.jpg")
        os.symlink(str(tmp_path / "elsewhere" / "obj"), outside)
        assert inspect_media_row({"file_path": outside}, media_root).state == KEPT
        assert inspect_media_row({"type": "geo", "file_path": "/x.bin"}, media_root).state == PLACEHOLDER
        assert inspect_media_row({"file_path": None}, media_root).state == MISSING

    def test_without_a_hash_only_a_telegram_file_name_of_the_right_size_matches(self, media_root):
        legacy = _legacy_copy(media_root)
        path = os.path.join(media_root, str(CHAT), FILE)
        assert inspect_media_row({"file_path": path, "file_size": len(BYTES)}, media_root).source == legacy
        assert inspect_media_row({"file_path": path, "file_size": 3}, media_root).state == MISSING
        other = os.path.join(media_root, LEGACY, "12_photo.jpg")
        _write(other)
        row = {"file_path": os.path.join(media_root, str(CHAT), "12_photo.jpg")}
        assert inspect_media_row(row, media_root).state == MISSING

    def test_chat_folder_alternates_and_path_resolution(self, media_root):
        assert set(chat_folder_alternates("-1001234567890")) == {"1234567890", "-1234567890"}
        assert chat_folder_alternates("_shared") == []
        assert resolve_stored_media_path(f"{CHAT}/{FILE}", media_root) == os.path.join(media_root, str(CHAT), FILE)
        assert resolve_stored_media_path("/elsewhere/x.jpg", media_root) == "/elsewhere/x.jpg"
        assert resolve_stored_media_path(None, media_root) is None


class TestCheckMedia:
    async def test_dry_run_changes_nothing_then_repair_fixes_and_the_next_check_is_clean(self, adapter, media_root):
        link = _broken_link(media_root)
        _legacy_copy(media_root)
        await _add_media(adapter, "a_1", link)
        gone = os.path.join(media_root, str(CHAT), "6000000000000000002.jpg")
        await _add_media(adapter, "b_2", gone, file_name=os.path.basename(gone), content_hash="0" * 64)
        await _add_media(adapter, "c_3", "/x.bin", media_type="geo")

        report = await check_media(adapter, media_root)
        assert (report["checked"], report["broken_links"], report["missing_files"]) == (3, 1, 1)
        assert (report["restorable"], report["refetch"], report["placeholders"]) == (1, 1, 1)
        assert not os.path.exists(os.path.join(media_root, "_shared", FILE))
        assert (await _media(adapter, "b_2")).downloaded == 1

        report = await check_media(adapter, media_root, repair=True)
        assert (report["restored"], report["refetch"]) == (1, 1)
        assert (await _media(adapter, "b_2")).file_path == gone

        report = await check_media(adapter, media_root)
        assert report["broken_links"] == report["missing_files"] == 0
        assert any("Restored" in line for line in format_media_check(report, repair=True))

    async def test_a_chat_filter_skips_other_chats(self, adapter, media_root):
        await _add_media(adapter, "a_1", os.path.join(media_root, "-5", FILE), chat_id=-5)
        assert (await check_media(adapter, media_root, chat_id=CHAT))["checked"] == 0

    async def test_an_invisible_media_folder_is_refused(self, adapter, tmp_path):
        with pytest.raises(RuntimeError):
            await check_media(adapter, str(tmp_path / "not-mounted"))

    def _args(self, repair=False):
        return SimpleNamespace(repair=repair, chat_id=None)

    async def _run_cli(self, report=None, error=None, repair=False):
        config = SimpleNamespace(media_path="/m")
        with (
            patch("src.config.Config", return_value=config),
            patch("src.config.setup_logging"),
            patch("src.db.create_adapter", AsyncMock(return_value=MagicMock())),
            patch("src.db.close_adapter", AsyncMock()),
            patch("src.media_integrity.check_media", AsyncMock(return_value=report, side_effect=error)),
        ):
            return await cli.run_check_media(self._args(repair))

    async def test_cli_exit_codes(self, capsys):
        clean = dict.fromkeys(
            ["checked", "present", "broken_links", "missing_files", "restorable", "refetch", "refetch_failed", "restored", "restore_failed", "kept", "placeholders"],
            0,
        )
        assert await self._run_cli(clean) == 0
        assert await self._run_cli({**clean, "missing_files": 1}) == 1
        assert await self._run_cli({**clean, "refetch_failed": 1}, repair=True) == 1
        assert await self._run_cli({**clean, "missing_files": 1, "refetch": 1}, repair=True) == 0
        assert await self._run_cli(error=OSError("/secret/path")) == 1
        assert "/secret/path" not in capsys.readouterr().err

    def test_the_parser_knows_check_media(self):
        args = cli.create_parser().parse_args(["check-media", "--repair", "-c", "-5"])
        assert (args.command, args.repair, args.chat_id) == ("check-media", True, -5)


def _backup(db, media_root):
    backup = TelegramBackup.__new__(TelegramBackup)
    backup.db = db
    backup.config = SimpleNamespace(media_path=media_root, skip_media_chat_ids=set())
    backup.client = MagicMock()
    return backup


class TestVerifyMedia:
    async def test_a_broken_link_is_restored_from_a_copy_without_asking_telegram(self, adapter, media_root):
        link = _broken_link(media_root)
        _legacy_copy(media_root)
        await _add_media(adapter, "a_1", link)
        backup = _backup(adapter, media_root)
        with patch("src.telegram_backup.call_with_flood_retry", AsyncMock()) as fetch:
            await backup._verify_and_redownload_media()
        fetch.assert_not_awaited()
        assert _read(link) == BYTES

    async def test_a_live_link_and_a_placeholder_are_left_alone(self, adapter, media_root):
        _write(os.path.join(media_root, "_shared", FILE))
        os.symlink(os.path.join("..", "_shared", FILE), os.path.join(media_root, str(CHAT), FILE))
        await _add_media(adapter, "a_1", os.path.join(media_root, str(CHAT), FILE))
        await _add_media(adapter, "b_2", os.path.join(media_root, str(CHAT), "x.bin"), media_type="geo")
        backup = _backup(adapter, media_root)
        with patch("src.telegram_backup.call_with_flood_retry", AsyncMock()) as fetch:
            await backup._verify_and_redownload_media()
        fetch.assert_not_awaited()

    def test_a_download_under_a_new_name_also_fills_the_old_link_and_keeps_its_path(self, media_root):
        link = _broken_link(media_root)
        new = os.path.join(media_root, str(CHAT), "6000000000000000009.jpg")
        _write(new)
        backup = _backup(None, media_root)
        result = backup._fill_broken_row_path({"file_path": link}, {"downloaded": True, "file_path": new})
        assert result["file_path"] == link
        assert _read(link) == BYTES
        # Nothing to fill: the result is unchanged.
        plain = {"downloaded": True, "file_path": new}
        assert backup._fill_broken_row_path({"file_path": new}, plain) is plain
        assert backup._fill_broken_row_path(None, None) is None


class TestSkipMediaCleanup:
    async def test_an_entry_another_row_names_stays(self, adapter, media_root):
        entry = os.path.join(media_root, str(CHAT), FILE)
        _write(entry)
        await _add_media(adapter, "own_1", entry)
        await _add_media(adapter, "other_2", entry, chat_id=-9)
        mine = os.path.join(media_root, str(CHAT), "mine.jpg")
        _write(mine)
        await _add_media(adapter, "own_3", mine, file_name="mine.jpg")
        await _backup(adapter, media_root)._cleanup_existing_media(CHAT)
        assert os.path.exists(entry)
        assert not os.path.exists(mine)

    async def test_a_failed_reference_check_keeps_every_file(self, adapter, media_root):
        entry = os.path.join(media_root, str(CHAT), FILE)
        _write(entry)
        await _add_media(adapter, "own_1", entry)
        adapter.referenced_file_paths = AsyncMock(side_effect=RuntimeError("db"))
        await _backup(adapter, media_root)._cleanup_existing_media(CHAT)
        assert os.path.exists(entry)
        assert await adapter.get_media_for_chat(CHAT) == []

    async def test_a_failed_row_delete_removes_no_file(self, adapter, media_root):
        entry = os.path.join(media_root, str(CHAT), FILE)
        _write(entry)
        await _add_media(adapter, "own_1", entry)
        adapter.delete_media_for_chat = AsyncMock(side_effect=RuntimeError("db"))
        await _backup(adapter, media_root)._cleanup_existing_media(CHAT)
        assert os.path.exists(entry)

