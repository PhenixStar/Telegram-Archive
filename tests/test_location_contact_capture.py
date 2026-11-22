"""Locations, venues, live locations and contacts are kept in full, as cards need them.

The payload helpers (venue ids, live-location heading and time, the contact's
vCard, the vCard reader older rows need), and the backup's capture of a
location row with its map picture. Demo data only.
"""

from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from telethon.tl.types import (
    GeoPoint,
    GeoPointEmpty,
    MessageMediaContact,
    MessageMediaGeo,
    MessageMediaGeoLive,
    MessageMediaVenue,
)

from src.message_utils import (
    MAP_NOT_SERVED_REASON,
    METADATA_ONLY_MEDIA_TYPES,
    PAYLOAD_BACKFILL_TYPES,
    VCARD_MAX_BYTES,
    contact_payload_from_vcard,
    extract_extended_media_details,
    message_seen_at,
    payload_has_point,
)
from src.telegram_backup import TelegramBackup

CHAT = -1001000000077
SENT = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
MAP_FILE = "map_0123456789abcdef.png"


def _geo(lat=40.416775, long=-3.70379, access_hash=5550100, accuracy_radius=None):
    return GeoPoint(long=long, lat=lat, access_hash=access_hash, accuracy_radius=accuracy_radius)


class TestPayloads:
    def test_a_venue_keeps_its_ids_and_accuracy(self):
        media = MessageMediaVenue(
            geo=_geo(accuracy_radius=25),
            title="Demo Cafe",
            address="1 Example St",
            provider="foursquare",
            venue_id="v-1",
            venue_type="food/cafe",
        )
        kind, details = extract_extended_media_details(media)
        assert kind == "venue"
        assert (details["venue_id"], details["venue_type"], details["accuracy_radius"]) == ("v-1", "food/cafe", 25)

    def test_a_live_location_keeps_heading_and_when_it_was_seen(self):
        media = MessageMediaGeoLive(geo=_geo(accuracy_radius=10), period=900, heading=90)
        seen = datetime(2026, 3, 1, 14, 5, tzinfo=timezone(timedelta(hours=2)))
        kind, details = extract_extended_media_details(media, seen_at=seen)
        assert kind == "geo_live"
        assert (details["heading"], details["accuracy_radius"], details["period"]) == (90, 10, 900)
        # Naive UTC, as every stored date.
        assert details["at"] == "2026-03-01T12:05:00"

    def test_a_live_location_with_no_read_time_has_no_at(self):
        _, details = extract_extended_media_details(MessageMediaGeoLive(geo=_geo(), period=60))
        assert "at" not in details

    def test_a_contact_keeps_its_vcard(self):
        media = MessageMediaContact(
            phone_number="15550100", first_name="Demo", last_name="User", vcard="BEGIN:VCARD", user_id=7
        )
        _, details = extract_extended_media_details(media)
        assert details["vcard"] == "BEGIN:VCARD"

    def test_an_empty_point_keeps_no_position(self):
        _, details = extract_extended_media_details(MessageMediaGeo(geo=GeoPointEmpty()))
        assert details == {}
        assert not payload_has_point(details)

    def test_payload_has_point_wants_two_real_numbers(self):
        assert payload_has_point({"lat": 1.5, "long": 0})
        assert not payload_has_point({"lat": True, "long": 1.0})
        assert not payload_has_point({"lat": "1", "long": 1.0})
        assert not payload_has_point(None)

    def test_the_seen_time_counts_a_hidden_edit(self):
        edited = SENT + timedelta(minutes=5)
        message = MagicMock(edit_date=edited, edit_hide=True, date=SENT)
        assert message_seen_at(message) == edited
        assert message_seen_at(MagicMock(edit_date=None, date=SENT)) == SENT

    def test_the_backfill_kinds_are_metadata_only(self):
        assert set(PAYLOAD_BACKFILL_TYPES) <= METADATA_ONLY_MEDIA_TYPES
        assert len(MAP_NOT_SERVED_REASON) <= 16  # media.skip_reason is String(16)


TELETHON_VCARD = (
    b"BEGIN:VCARD\nVERSION:4.0\nN:Demo;User;;;\nFN:Demo User\nTEL;TYPE=cell;VALUE=uri:tel:+15550100\nEND:VCARD"
)


class TestVcard:
    def test_a_telethon_vcard_reads_back_as_a_payload(self):
        assert contact_payload_from_vcard(TELETHON_VCARD) == {
            "first_name": "Demo",
            "last_name": "User",
            "phone_number": "15550100",
            "vcard": TELETHON_VCARD.decode(),
        }

    def test_folded_lines_and_crlf_are_read(self):
        data = b"BEGIN:VCARD\r\nN:De\r\n mo;User;;;\r\nTEL:+1555\r\nEND:VCARD\r\n"
        payload = contact_payload_from_vcard(data)
        assert (payload["first_name"], payload["phone_number"]) == ("Demo", "1555")

    def test_the_full_name_stands_in_for_a_missing_n(self):
        payload = contact_payload_from_vcard(b"BEGIN:VCARD\nFN:Demo User\nEND:VCARD")
        assert (payload["first_name"], payload["last_name"], payload["phone_number"]) == ("Demo User", "", "")

    @pytest.mark.parametrize(
        "data",
        [
            b"",
            b"not a vcard",
            b"\xff\xfe\x00",
            b"BEGIN:VCARD\nVERSION:4.0\nEND:VCARD",
            b"BEGIN:VCARD\n" + b"X" * VCARD_MAX_BYTES,
            None,
        ],
        ids=["empty", "text", "not-utf8", "no-content", "too-large", "none"],
    )
    def test_anything_else_is_none(self, data):
        assert contact_payload_from_vcard(data) is None


# ---------------------------------------------------------------------------
# Capture: the backup's media row of a location
# ---------------------------------------------------------------------------


def _message(media, message_id=42):
    msg = MagicMock()
    msg.reply_to = None
    msg.id = message_id
    msg.sender_id = 111
    msg.sender = None
    msg.date = SENT
    msg.text = ""
    msg.raw_text = ""
    msg.message = ""
    msg.entities = None
    msg.reply_to_msg_id = None
    msg.edit_date = None
    msg.edit_hide = False
    msg.out = False
    msg.grouped_id = None
    msg.media = media
    msg.fwd_from = None
    msg.post_author = None
    msg.action = None
    msg.reactions = None
    return msg


def _backup(tmp_path, existing=None, preview=None):
    backup = TelegramBackup.__new__(TelegramBackup)
    backup.client = MagicMock()
    backup.db = MagicMock(
        upsert_user=AsyncMock(),
        keep_replaced_media=AsyncMock(return_value=False),
        get_media_for_message=AsyncMock(return_value=existing),
    )
    backup.config = MagicMock()
    backup.config.media_path = str(tmp_path)
    backup.config.should_download_media_for_chat = MagicMock(return_value=True)
    backup._process_media = AsyncMock(side_effect=AssertionError("a location or contact has no file to download"))
    backup._resolve_forward_source_name = AsyncMock(return_value=None)
    backup._map_preview = AsyncMock(return_value=preview or {"status": "error"})
    return backup


def _saved(tmp_path):
    return {
        "status": "saved",
        "file_path": str(tmp_path / str(CHAT) / MAP_FILE),
        "file_name": MAP_FILE,
        "file_size": 10,
        "mime_type": "image/png",
        "width": 640,
        "height": 480,
    }


class TestCapture:
    async def test_a_location_keeps_its_payload_and_a_metadata_row_by_default(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FETCH_MAP_PREVIEWS", "false")
        backup = _backup(tmp_path)

        data = await backup._process_message(_message(MessageMediaGeo(geo=_geo())), CHAT)

        assert data["raw_data"]["geo"]["lat"] == pytest.approx(40.416775)
        assert data["_media_data"] == {
            "id": f"{CHAT}_42_geo",
            "type": "geo",
            "message_id": 42,
            "chat_id": CHAT,
            "downloaded": False,
        }
        backup._map_preview.assert_not_awaited()

    async def test_a_venue_or_live_location_writes_no_row_without_a_picture(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FETCH_MAP_PREVIEWS", "false")
        backup = _backup(tmp_path)
        venue = MessageMediaVenue(geo=_geo(), title="Demo Cafe", address="", provider="", venue_id="", venue_type="")

        data = await backup._process_message(_message(venue), CHAT)

        assert data["raw_data"]["venue"]["title"] == "Demo Cafe"
        assert "_media_data" not in data

    async def test_with_capture_on_the_picture_goes_on_the_row(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FETCH_MAP_PREVIEWS", "true")
        backup = _backup(tmp_path, preview=_saved(tmp_path))

        data = await backup._process_message(_message(MessageMediaGeoLive(geo=_geo(), period=900)), CHAT)

        row = data["_media_data"]
        assert (row["id"], row["type"], row["file_name"], row["downloaded"]) == (
            f"{CHAT}_42_geo_live",
            "geo_live",
            MAP_FILE,
            True,
        )
        assert (row["width"], row["height"], row["mime_type"]) == (640, 480, "image/png")

    async def test_a_refusal_marks_the_row_so_it_is_not_asked_again(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FETCH_MAP_PREVIEWS", "true")
        backup = _backup(tmp_path, preview={"status": "not_served"})
        venue = MessageMediaVenue(geo=_geo(), title="Demo Cafe", address="", provider="", venue_id="", venue_type="")

        data = await backup._process_message(_message(venue), CHAT)

        assert data["_media_data"]["skip_reason"] == MAP_NOT_SERVED_REASON
        assert data["_media_data"]["downloaded"] is False

    async def test_a_row_holding_its_picture_is_not_written_again(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FETCH_MAP_PREVIEWS", "true")
        existing = {"id": f"{CHAT}_42_geo", "type": "geo", "file_path": f"/data/media/{CHAT}/{MAP_FILE}"}
        backup = _backup(tmp_path, existing=existing, preview=_saved(tmp_path))

        data = await backup._process_message(_message(MessageMediaGeo(geo=_geo())), CHAT)

        assert "_media_data" not in data
        backup._map_preview.assert_not_awaited()

    async def test_a_moved_live_location_gets_the_new_points_picture(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FETCH_MAP_PREVIEWS", "true")
        existing = {"id": f"{CHAT}_42_geo_live", "type": "geo_live", "file_path": f"/x/{MAP_FILE}"}
        backup = _backup(tmp_path, existing=existing, preview=_saved(tmp_path))

        data = await backup._process_message(_message(MessageMediaGeoLive(geo=_geo(), period=900)), CHAT)

        backup._map_preview.assert_awaited_once()
        assert data["_media_data"]["downloaded"] is True

    async def test_a_contact_is_a_metadata_row_and_no_vcard_file(self, tmp_path):
        backup = _backup(tmp_path)
        contact = MessageMediaContact(phone_number="15550100", first_name="Demo", last_name="", vcard="", user_id=0)

        data = await backup._process_message(_message(contact), CHAT)

        assert data["raw_data"]["contact"]["phone_number"] == "15550100"
        assert data["_media_data"] == {
            "id": f"{CHAT}_42_contact",
            "type": "contact",
            "message_id": 42,
            "chat_id": CHAT,
            "downloaded": False,
        }

    async def test_media_off_for_the_chat_writes_no_row(self, tmp_path):
        backup = _backup(tmp_path)
        backup.config.should_download_media_for_chat = MagicMock(return_value=False)

        data = await backup._process_message(_message(MessageMediaGeo(geo=_geo())), CHAT)

        assert "geo" in data["raw_data"]
        assert "_media_data" not in data

    async def test_a_flood_answer_pauses_the_pictures_for_the_run(self, tmp_path, monkeypatch):
        backup = _backup(tmp_path)
        del backup._map_preview  # the real one
        calls = []

        async def fake_fetch(client, media, chat_dir, *, flood_sleep_threshold):
            calls.append(chat_dir)
            return {"status": "flood", "seconds": 900}

        monkeypatch.setattr("src.backup_extraction.fetch_map_preview", fake_fetch)
        media = MessageMediaGeo(geo=_geo())

        assert (await backup._map_preview(media, CHAT))["status"] == "flood"
        assert (await backup._map_preview(media, CHAT))["status"] == "paused"
        assert calls == [str(tmp_path / str(CHAT))]
