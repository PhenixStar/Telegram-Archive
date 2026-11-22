"""backfill-payloads: old locations and contacts get their payload and map picture, explicitly.

Messages archived before the payload was kept have a ``geo`` or ``contact``
media row and no raw_data key. The command re-reads them from Telegram, adds
only the missing key, fetches map pictures, recovers a contact from the vCard
file Telethon left when Telegram no longer serves it, and clears leftover
paths. A dry run unless --apply. Real SQLite, a fake Telegram. Demo data only.
"""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from telethon.errors import ChannelPrivateError, FloodWaitError
from telethon.tl.types import (
    GeoPoint,
    MessageMediaContact,
    MessageMediaGeo,
    MessageMediaGeoLive,
    MessageMediaPhoto,
    MessageMediaVenue,
)

import src.telegram_backup as telegram_backup
from src.__main__ import create_parser
from src.db.adapter import DatabaseAdapter
from src.db.base import DatabaseManager
from src.db.models import Media, Message
from src.message_utils import MAP_NOT_SERVED_REASON
from src.telegram_backup import TelegramBackup

CHAT = -1001000000077
OTHER_CHAT = -1001000000078
SENT = datetime(2026, 3, 1, 12, 0)
MAP_FILE = "map_0123456789abcdef.png"
TELETHON_VCARD = (
    b"BEGIN:VCARD\nVERSION:4.0\nN:Demo;User;;;\nFN:Demo User\nTEL;TYPE=cell;VALUE=uri:tel:+15550100\nEND:VCARD"
)


@pytest.fixture
async def adapter(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'payloads.db'}")
    await manager.init()
    try:
        yield DatabaseAdapter(manager)
    finally:
        await manager.close()


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch):
    monkeypatch.setattr(telegram_backup, "DETAILS_BACKFILL_PAUSE_SECONDS", 0)


@pytest.fixture
def media_root(tmp_path):
    root = tmp_path / "media"
    (root / str(CHAT)).mkdir(parents=True)
    (root / "keep").write_text("x")  # a visibly mounted media folder is never empty
    return root


def _geo(lat=40.416775, long=-3.70379, access_hash=5550100):
    return GeoPoint(long=long, lat=lat, access_hash=access_hash, accuracy_radius=None)


def _contact():
    return MessageMediaContact(phone_number="15550100", first_name="Demo", last_name="User", vcard="", user_id=7)


async def _seed(adapter, message_id, raw_data=None, media=None, chat_id=CHAT):
    await adapter.upsert_chat({"id": chat_id, "type": "group", "title": "fixture chat"})
    await adapter.insert_message(
        {"id": message_id, "chat_id": chat_id, "sender_id": 4242, "date": SENT, "text": "", "raw_data": raw_data or {}}
    )
    if media is not None:
        await adapter.insert_media({"message_id": message_id, "chat_id": chat_id, **media})


async def _raw(adapter, message_id, chat_id=CHAT) -> dict:
    async with adapter.db_manager.async_session_factory() as session:
        row = await session.get(Message, (message_id, chat_id))
        return json.loads(row.raw_data)


async def _media(adapter, media_id) -> Media | None:
    async with adapter.db_manager.async_session_factory() as session:
        return (await session.execute(select(Media).where(Media.id == media_id))).scalar_one_or_none()


def _telegram_message(message_id, media):
    return SimpleNamespace(id=message_id, media=media, edit_date=None, edit_hide=False, date=SENT.replace(tzinfo=UTC))


def _backup(adapter, media_root, served: dict | Exception, maps: list | None = None):
    """A backup on the real adapter whose Telegram serves ``served`` ({chat: [messages]} or a refusal)."""
    backup = TelegramBackup.__new__(TelegramBackup)
    backup.db = adapter
    backup.config = MagicMock()
    backup.config.media_path = str(media_root)
    backup.config.should_download_media_for_chat = MagicMock(return_value=True)
    backup.client = MagicMock()
    if isinstance(served, Exception):
        backup.client.get_entity = AsyncMock(side_effect=served)
    else:
        backup.client.get_entity = AsyncMock(side_effect=lambda chat: SimpleNamespace(id=chat))

    async def get_messages(entity, ids):
        by_id = {m.id: m for m in served.get(entity.id, [])}
        return [by_id.get(i) for i in ids]

    backup.client.get_messages = AsyncMock(side_effect=get_messages)
    answers = list(maps or [])

    async def map_preview(media, chat_id):
        answer = answers.pop(0) if answers else {"status": "error"}
        if answer.get("status") == "saved":
            path = media_root / str(chat_id) / answer.get("file_name", MAP_FILE)
            path.write_bytes(b"\x89PNG\r\n\x1a\nmap")
            return {
                "status": "saved",
                "file_path": str(path),
                "file_name": path.name,
                "file_size": path.stat().st_size,
                "mime_type": "image/png",
                "width": 640,
                "height": 480,
            }
        return answer

    backup._map_preview = AsyncMock(side_effect=map_preview)
    return backup


class TestPayloads:
    async def test_a_dry_run_counts_and_writes_nothing(self, adapter, media_root):
        await _seed(adapter, 1, media={"id": f"{CHAT}_1_geo", "type": "geo"})
        backup = _backup(adapter, media_root, {CHAT: [_telegram_message(1, MessageMediaGeo(geo=_geo()))]})

        summary = await backup.backfill_payloads()

        assert summary["kinds"]["geo"] == {"filled": 1, "already_present": 0, "not_served": 0}
        assert summary["maps"]["saved"] == 1  # would fetch
        assert "geo" not in await _raw(adapter, 1)
        backup._map_preview.assert_not_awaited()

    async def test_apply_adds_only_the_missing_key_and_the_picture(self, adapter, media_root):
        await _seed(adapter, 1, raw_data={"entities": [], "note": "kept"}, media={"id": f"{CHAT}_1_geo", "type": "geo"})
        backup = _backup(
            adapter, media_root, {CHAT: [_telegram_message(1, MessageMediaGeo(geo=_geo()))]}, maps=[{"status": "saved"}]
        )

        summary = await backup.backfill_payloads(apply=True)

        raw = await _raw(adapter, 1)
        assert raw["note"] == "kept" and raw["entities"] == []
        assert raw["geo"]["lat"] == pytest.approx(40.416775)
        row = await _media(adapter, f"{CHAT}_1_geo")
        assert (row.file_name, row.downloaded, row.width) == (MAP_FILE, 1, 640)
        assert (summary["kinds"]["geo"]["filled"], summary["maps"]["saved"]) == (1, 1)

        # A second run has nothing left to do.
        again = await _backup(adapter, media_root, {CHAT: []}).backfill_payloads(apply=True)
        assert again["chats_scanned"] == 0

    async def test_a_key_stored_meanwhile_is_never_replaced(self, adapter, media_root):
        await _seed(adapter, 1, media={"id": f"{CHAT}_1_contact", "type": "contact"})
        backup = _backup(adapter, media_root, {CHAT: [_telegram_message(1, _contact())]})
        assert await backup._add_missing_raw_data_keys(CHAT, 1, {"contact": {"first_name": "Earlier"}})

        assert not await backup._add_missing_raw_data_keys(CHAT, 1, {"contact": {"first_name": "Later"}})
        assert (await _raw(adapter, 1))["contact"] == {"first_name": "Earlier"}

    async def test_a_message_telegram_no_longer_serves_is_counted(self, adapter, media_root):
        await _seed(adapter, 1, media={"id": f"{CHAT}_1_geo", "type": "geo"})
        await _seed(adapter, 2, media={"id": f"{CHAT}_2_geo", "type": "geo"})
        photo = MessageMediaPhoto(photo=None)
        backup = _backup(adapter, media_root, {CHAT: [_telegram_message(2, photo)]})

        summary = await backup.backfill_payloads(apply=True)

        assert summary["kinds"]["geo"]["not_served"] == 2
        assert "geo" not in await _raw(adapter, 1)

    async def test_a_refused_chat_is_counted_and_skipped(self, adapter, media_root):
        await _seed(adapter, 1, media={"id": f"{CHAT}_1_geo", "type": "geo"})
        backup = _backup(adapter, media_root, ChannelPrivateError(request=None))

        summary = await backup.backfill_payloads(apply=True)

        assert (summary["chats_unavailable"], summary["kinds"]["geo"]["not_served"]) == (1, 1)

    async def test_a_flood_wait_stops_the_run(self, adapter, media_root):
        await _seed(adapter, 1, media={"id": f"{CHAT}_1_geo", "type": "geo"})
        await _seed(adapter, 1, media={"id": f"{OTHER_CHAT}_1_geo", "type": "geo"}, chat_id=OTHER_CHAT)
        error = FloodWaitError(request=None, capture=0)
        error.seconds = 4000
        backup = _backup(adapter, media_root, error)

        summary = await backup.backfill_payloads(apply=True)

        assert summary["flood_wait_seconds"] == 4000
        assert backup.client.get_entity.await_count == 1

    async def test_one_chat_only(self, adapter, media_root):
        await _seed(adapter, 1, media={"id": f"{CHAT}_1_geo", "type": "geo"})
        await _seed(adapter, 1, media={"id": f"{OTHER_CHAT}_1_geo", "type": "geo"}, chat_id=OTHER_CHAT)
        backup = _backup(adapter, media_root, {CHAT: [_telegram_message(1, MessageMediaGeo(geo=_geo()))]})

        summary = await backup.backfill_payloads(chat_id=CHAT)

        assert summary["chats_scanned"] == 1
        backup.client.get_entity.assert_awaited_once_with(CHAT)


class TestContactsAndLeftovers:
    async def test_a_contact_telegram_still_serves_clears_its_vcard_path(self, adapter, media_root):
        vcard = media_root / str(CHAT) / "1_20260301_120000.bin"
        vcard.write_bytes(TELETHON_VCARD)
        media = {"id": f"{CHAT}_1_contact", "type": "contact", "file_path": str(vcard), "downloaded": True}
        await _seed(adapter, 1, media=media)
        backup = _backup(adapter, media_root, {CHAT: [_telegram_message(1, _contact())]})

        summary = await backup.backfill_payloads(apply=True)

        assert (await _raw(adapter, 1))["contact"]["user_id"] == 7
        row = await _media(adapter, f"{CHAT}_1_contact")
        assert (row.file_path, row.downloaded) == (None, 0)
        assert summary["paths_cleared"] == 1
        assert vcard.read_bytes() == TELETHON_VCARD  # nothing on disk is touched

    async def test_a_contact_no_longer_served_is_read_from_its_vcard(self, adapter, media_root):
        vcard = media_root / str(CHAT) / "1_20260301_120000.bin"
        vcard.write_bytes(TELETHON_VCARD)
        media = {"id": f"{CHAT}_1_contact", "type": "contact", "file_path": str(vcard), "downloaded": True}
        await _seed(adapter, 1, media=media)
        backup = _backup(adapter, media_root, {CHAT: []})

        summary = await backup.backfill_payloads(apply=True)

        contact = (await _raw(adapter, 1))["contact"]
        assert (contact["first_name"], contact["phone_number"]) == ("Demo", "15550100")
        assert (summary["vcards_recovered"], summary["paths_cleared"]) == (1, 1)
        assert (await _media(adapter, f"{CHAT}_1_contact")).file_path is None

    async def test_an_unreadable_file_keeps_its_path(self, adapter, media_root):
        other = media_root / str(CHAT) / "1_20260301_120000.bin"
        other.write_bytes(b"not a vcard")
        media = {"id": f"{CHAT}_1_contact", "type": "contact", "file_path": str(other), "downloaded": True}
        await _seed(adapter, 1, media=media)

        summary = await _backup(adapter, media_root, {CHAT: []}).backfill_payloads(apply=True)

        assert summary["paths_kept"] == 1
        assert (await _media(adapter, f"{CHAT}_1_contact")).file_path == str(other)

    async def test_without_a_visible_media_folder_every_path_is_kept(self, adapter, tmp_path):
        empty_root = tmp_path / "unmounted"
        empty_root.mkdir()
        media = {"id": f"{CHAT}_1_contact", "type": "contact", "file_path": "/gone/1.bin", "downloaded": True}
        await _seed(adapter, 1, media=media)

        summary = await _backup(adapter, empty_root, {CHAT: []}).backfill_payloads(apply=True)

        assert summary["paths_kept"] == 1
        assert (await _media(adapter, f"{CHAT}_1_contact")).file_path == "/gone/1.bin"

    async def test_a_batch_that_failed_keeps_its_paths(self, adapter, media_root):
        vcard = media_root / str(CHAT) / "1.bin"
        vcard.write_bytes(TELETHON_VCARD)
        media = {"id": f"{CHAT}_1_contact", "type": "contact", "file_path": str(vcard), "downloaded": True}
        await _seed(adapter, 1, media=media)
        backup = _backup(adapter, media_root, {CHAT: []})
        backup.client.get_messages = AsyncMock(side_effect=ConnectionError("down"))

        summary = await backup.backfill_payloads(apply=True)

        assert summary["errors"] == 1 and summary["vcards_recovered"] == 0
        assert (await _media(adapter, f"{CHAT}_1_contact")).file_path == str(vcard)


class TestMaps:
    async def test_an_old_venue_with_no_row_gets_a_row_with_its_picture(self, adapter, media_root):
        await _seed(adapter, 1, raw_data={"venue": {"title": "Demo Cafe", "lat": 40.4, "long": -3.7}})
        venue = MessageMediaVenue(geo=_geo(), title="Demo Cafe", address="", provider="", venue_id="", venue_type="")
        backup = _backup(adapter, media_root, {CHAT: [_telegram_message(1, venue)]}, maps=[{"status": "saved"}])

        summary = await backup.backfill_payloads(apply=True)

        row = await _media(adapter, f"{CHAT}_1_venue")
        assert (row.type, row.file_name, row.message_id) == ("venue", MAP_FILE, 1)
        assert summary["maps"]["saved"] == 1
        # Kept: the second run lists nothing.
        assert (await _backup(adapter, media_root, {CHAT: []}).backfill_payloads())["chats_scanned"] == 0

    async def test_a_refusal_is_marked_and_not_asked_again(self, adapter, media_root):
        await _seed(adapter, 1, raw_data={"geo_live": {"lat": 40.4, "long": -3.7}})
        live = MessageMediaGeoLive(geo=_geo(), period=900)
        backup = _backup(adapter, media_root, {CHAT: [_telegram_message(1, live)]}, maps=[{"status": "not_served"}])

        summary = await backup.backfill_payloads(apply=True)

        assert summary["maps"]["not_served"] == 1
        row = await _media(adapter, f"{CHAT}_1_geo_live")
        assert (row.skip_reason, row.file_path, row.downloaded) == (MAP_NOT_SERVED_REASON, None, 0)
        assert (await _backup(adapter, media_root, {CHAT: []}).backfill_payloads())["chats_scanned"] == 0

    async def test_a_point_telegram_cannot_draw_is_marked_with_no_request(self, adapter, media_root):
        await _seed(
            adapter, 1, raw_data={"geo": {"lat": 40.4, "long": -3.7}}, media={"id": f"{CHAT}_1_geo", "type": "geo"}
        )
        no_hash = MessageMediaGeo(geo=_geo(access_hash=0))
        backup = _backup(adapter, media_root, {CHAT: [_telegram_message(1, no_hash)]})

        summary = await backup.backfill_payloads(apply=True)

        assert summary["maps"]["no_point"] == 1
        backup._map_preview.assert_not_awaited()
        assert (await _media(adapter, f"{CHAT}_1_geo")).skip_reason == MAP_NOT_SERVED_REASON

    async def test_a_picture_is_never_taken_for_a_leftover(self, adapter, media_root):
        picture = media_root / str(CHAT) / MAP_FILE
        picture.write_bytes(b"\x89PNG\r\n\x1a\nmap")
        media = {
            "id": f"{CHAT}_1_geo",
            "type": "geo",
            "file_path": str(picture),
            "file_name": MAP_FILE,
            "downloaded": True,
        }
        await _seed(adapter, 1, raw_data={"geo": {"lat": 40.4, "long": -3.7}}, media=media)

        summary = await _backup(adapter, media_root, {CHAT: []}).backfill_payloads(apply=True)

        assert summary["chats_scanned"] == 0
        assert (await _media(adapter, f"{CHAT}_1_geo")).file_path == str(picture)

    async def test_the_cap_defers_the_rest(self, adapter, media_root, monkeypatch):
        monkeypatch.setattr(telegram_backup, "MAP_PREVIEW_BACKFILL_MAX_PER_RUN", 1)
        for message_id in (1, 2):
            await _seed(
                adapter,
                message_id,
                raw_data={"geo": {"lat": 40.4, "long": -3.7}},
                media={"id": f"{CHAT}_{message_id}_geo", "type": "geo"},
            )
        served = {CHAT: [_telegram_message(i, MessageMediaGeo(geo=_geo())) for i in (1, 2)]}

        summary = await _backup(adapter, media_root, served).backfill_payloads()

        assert (summary["maps"]["saved"], summary["maps"]["deferred"]) == (1, 1)

    async def test_a_chat_media_is_off_for_fetches_no_picture(self, adapter, media_root):
        await _seed(
            adapter, 1, raw_data={"geo": {"lat": 40.4, "long": -3.7}}, media={"id": f"{CHAT}_1_geo", "type": "geo"}
        )
        backup = _backup(adapter, media_root, {CHAT: [_telegram_message(1, MessageMediaGeo(geo=_geo()))]})
        backup.config.should_download_media_for_chat = MagicMock(return_value=False)

        summary = await backup.backfill_payloads(apply=True)

        assert summary["chats_scanned"] == 0
        backup.client.get_entity.assert_not_awaited()

    async def test_a_map_flood_wait_stops_the_run(self, adapter, media_root):
        for message_id in (1, 2):
            await _seed(
                adapter,
                message_id,
                raw_data={"geo": {"lat": 40.4, "long": -3.7}},
                media={"id": f"{CHAT}_{message_id}_geo", "type": "geo"},
            )
        served = {CHAT: [_telegram_message(i, MessageMediaGeo(geo=_geo())) for i in (1, 2)]}
        backup = _backup(adapter, media_root, served, maps=[{"status": "flood", "seconds": 900}])

        summary = await backup.backfill_payloads(apply=True)

        assert summary["flood_wait_seconds"] == 900
        assert backup._map_preview.await_count == 1


class TestCommand:
    def test_backfill_payloads_is_an_explicit_dry_run_by_default(self):
        args = create_parser().parse_args(["backfill-payloads"])
        assert (args.command, args.apply, args.chat_id) == ("backfill-payloads", False, None)
        args = create_parser().parse_args(["backfill-payloads", "--apply", "-c", "-100"])
        assert (args.apply, args.chat_id) == (True, -100)

    async def test_a_flood_wait_exits_non_zero(self, monkeypatch, capsys):
        from src import __main__ as cli

        summary = telegram_backup._empty_payload_backfill_summary()
        summary["flood_wait_seconds"] = 60
        monkeypatch.setattr("src.config.Config", MagicMock())
        monkeypatch.setattr("src.config.setup_logging", MagicMock())
        monkeypatch.setattr(telegram_backup, "run_backfill_payloads", AsyncMock(return_value=summary))

        code = await cli.run_backfill_payloads_cmd(create_parser().parse_args(["backfill-payloads"]))

        assert code == 1
        out = capsys.readouterr().out
        assert "[DRY RUN]" in out and "Nothing was written" in out
