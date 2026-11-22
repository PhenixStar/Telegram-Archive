"""A location's map picture, fetched from Telegram itself.

The official apps draw a location as a picture Telegram's servers render
(``upload.getWebFile`` with an ``inputWebFileGeoPointLocation`` sent to the
server config's ``webfile_dc_id``) and paint the pin over it. The archive makes
the same request and keeps the answer as the file of the location's own media
row. No third party sees the point. The Telegram side runs against a fake
client that records the requests. Demo coordinates only.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from telethon.errors import FloodWaitError, LocationInvalidError, RPCError
from telethon.tl.functions.help import GetConfigRequest
from telethon.tl.functions.upload import GetWebFileRequest
from telethon.tl.types import (
    GeoPoint,
    GeoPointEmpty,
    InputWebFileGeoPointLocation,
    MessageMediaGeo,
    MessageMediaGeoLive,
    MessageMediaVenue,
)

import src.map_preview as map_preview
from src.message_utils import MAP_PREVIEW_TYPES, is_map_preview_name

DEMO_LAT = 40.416775
DEMO_LONG = -3.70379
DEMO_HASH = 5550100
PNG = b"\x89PNG\r\n\x1a\n" + b"demo map picture"
JPEG = b"\xff\xd8\xff\xe0" + b"demo map picture"


def _geo(lat=DEMO_LAT, long=DEMO_LONG, access_hash=DEMO_HASH):
    return GeoPoint(long=long, lat=lat, access_hash=access_hash, accuracy_radius=None)


def _media(kind, geo=None):
    geo = geo if geo is not None else _geo()
    if kind == "geo":
        return MessageMediaGeo(geo=geo)
    if kind == "venue":
        return MessageMediaVenue(
            geo=geo, title="Demo Cafe", address="1 Example St", provider="", venue_id="", venue_type=""
        )
    if kind == "geo_live":
        return MessageMediaGeoLive(geo=geo, period=900)
    raise AssertionError(kind)


class FakeTelegram:
    """The client calls fetch_map_preview makes, recorded; ``answers`` are returned or raised in turn."""

    def __init__(self, answers=None, *, home_dc=2, webfile_dc=4):
        self.answers = list(answers) if answers is not None else [PNG]
        self.session = SimpleNamespace(dc_id=home_dc)
        self.webfile_dc = webfile_dc
        self._sender = "home-sender"
        self.calls = []  # (sender, request, flood_sleep_threshold)
        self.borrowed = []
        self.returned = []
        self.config_calls = 0

    async def __call__(self, request):
        assert isinstance(request, GetConfigRequest), request
        self.config_calls += 1
        return SimpleNamespace(webfile_dc_id=self.webfile_dc)

    async def _borrow_exported_sender(self, dc_id):
        self.borrowed.append(dc_id)
        return f"sender-{dc_id}"

    async def _return_exported_sender(self, sender):
        self.returned.append(sender)

    async def _call(self, sender, request, flood_sleep_threshold=None):
        self.calls.append((sender, request, flood_sleep_threshold))
        answer = self.answers.pop(0) if self.answers else PNG
        if isinstance(answer, BaseException):
            raise answer
        return SimpleNamespace(bytes=answer, mime_type="image/png", size=len(answer))


@pytest.fixture(autouse=True)
def _fresh_config(monkeypatch):
    """help.getConfig is read once per process; every test starts unread."""
    monkeypatch.setattr(map_preview, "_webfile_dc_id", None)


class TestFetch:
    async def test_asks_telegram_desktops_picture_on_the_webfile_data_centre(self, tmp_path):
        client = FakeTelegram()
        result = await map_preview.fetch_map_preview(client, _media("geo"), str(tmp_path), flood_sleep_threshold=60)

        assert result["status"] == "saved"
        ((sender, request, threshold),) = client.calls
        assert isinstance(request, GetWebFileRequest)
        assert (request.offset, request.limit) == (0, 512 * 1024)
        location = request.location
        assert isinstance(location, InputWebFileGeoPointLocation)
        assert (location.w, location.h, location.zoom, location.scale) == (320, 240, 15, 2)
        assert location.access_hash == DEMO_HASH
        assert (location.geo_point.lat, location.geo_point.long) == (DEMO_LAT, DEMO_LONG)
        # Sent on the server config's webfile_dc_id, through a borrowed sender that goes back.
        assert client.config_calls == 1
        assert sender == "sender-4" and client.borrowed == [4] and client.returned == ["sender-4"]
        assert threshold == 60

    async def test_from_the_webfile_data_centre_itself_the_own_sender_is_used(self, tmp_path):
        client = FakeTelegram(home_dc=4)
        await map_preview.fetch_map_preview(client, _media("venue"), str(tmp_path))
        assert client.calls[0][0] == "home-sender"
        assert client.borrowed == [] and client.returned == []

    async def test_the_server_config_is_read_once(self, tmp_path):
        client = FakeTelegram()
        await map_preview.fetch_map_preview(client, _media("geo"), str(tmp_path))
        await map_preview.fetch_map_preview(client, _media("geo", _geo(lat=1.5, long=2.5)), str(tmp_path))
        assert client.config_calls == 1
        assert len(client.calls) == 2

    async def test_no_config_answer_falls_back_to_data_centre_4(self, tmp_path):
        client = FakeTelegram(webfile_dc=0)
        await map_preview.fetch_map_preview(client, _media("geo"), str(tmp_path))
        assert client.borrowed == [4]

    @pytest.mark.parametrize("kind", MAP_PREVIEW_TYPES)
    async def test_each_kind_keeps_its_picture_on_disk(self, tmp_path, kind):
        result = await map_preview.fetch_map_preview(FakeTelegram(), _media(kind), str(tmp_path))
        assert result["status"] == "saved"
        assert is_map_preview_name(result["file_name"])
        assert result["file_path"] == str(tmp_path / result["file_name"])
        assert (tmp_path / result["file_name"]).read_bytes() == PNG
        assert (result["file_size"], result["mime_type"], result["width"], result["height"]) == (
            len(PNG),
            "image/png",
            640,
            480,
        )
        # No partial file is left behind.
        assert [p.name for p in tmp_path.iterdir()] == [result["file_name"]]

    async def test_the_extension_follows_the_bytes(self, tmp_path):
        result = await map_preview.fetch_map_preview(FakeTelegram([JPEG]), _media("geo"), str(tmp_path))
        assert result["file_name"].endswith(".jpg") and result["mime_type"] == "image/jpeg"

    async def test_an_answer_that_is_no_picture_writes_nothing(self, tmp_path):
        result = await map_preview.fetch_map_preview(FakeTelegram([b"<html>"]), _media("geo"), str(tmp_path))
        assert result == {"status": "error"}
        assert list(tmp_path.iterdir()) == []

    async def test_a_picture_in_several_parts_is_joined(self, tmp_path):
        first = PNG + b"x" * (512 * 1024 - len(PNG))
        client = FakeTelegram([first, b"tail"])
        result = await map_preview.fetch_map_preview(client, _media("geo"), str(tmp_path))
        assert [request.offset for _sender, request, _t in client.calls] == [0, 512 * 1024]
        assert (tmp_path / result["file_name"]).read_bytes() == first + b"tail"

    async def test_an_existing_picture_is_reused_with_no_request(self, tmp_path):
        stem = map_preview.map_preview_stem(DEMO_LAT, DEMO_LONG)
        kept = tmp_path / f"{stem}.jpg"
        kept.write_bytes(JPEG)
        client = FakeTelegram([PNG])

        result = await map_preview.fetch_map_preview(client, _media("venue"), str(tmp_path))

        assert client.calls == [] and client.config_calls == 0
        assert result["file_path"] == str(kept) and result["mime_type"] == "image/jpeg"
        assert kept.read_bytes() == JPEG

    async def test_the_name_is_the_point_and_never_the_message(self, tmp_path):
        one = await map_preview.fetch_map_preview(FakeTelegram(), _media("geo"), str(tmp_path))
        same = await map_preview.fetch_map_preview(FakeTelegram(), _media("geo_live"), str(tmp_path))
        other = await map_preview.fetch_map_preview(FakeTelegram(), _media("geo", _geo(lat=1.5)), str(tmp_path))
        assert one["file_name"] == same["file_name"] != other["file_name"]

    @pytest.mark.parametrize(
        "media",
        [
            MessageMediaGeo(geo=GeoPointEmpty()),
            MessageMediaGeo(geo=_geo(access_hash=0)),
            MessageMediaGeo(geo=None),
            MagicMock(),
        ],
        ids=["empty-point", "no-access-hash", "no-point", "magicmock"],
    )
    async def test_nothing_telegram_can_render_makes_no_request(self, tmp_path, media):
        client = FakeTelegram()
        assert await map_preview.fetch_map_preview(client, media, str(tmp_path)) == {"status": "no_point"}
        assert client.calls == [] and client.config_calls == 0
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.parametrize(
        ("error", "status"),
        [
            (LocationInvalidError(request=None), "not_served"),
            (RPCError(request=None, message="WEBFILE_NOT_AVAILABLE", code=400), "not_served"),
            (RPCError(request=None, message="SOMETHING_ELSE", code=400), "error"),
            (ConnectionError("down"), "error"),
        ],
        ids=["location-invalid", "webfile-not-available", "other-rpc", "network"],
    )
    async def test_a_refusal_or_an_error_writes_nothing(self, tmp_path, error, status):
        client = FakeTelegram([error])
        assert await map_preview.fetch_map_preview(client, _media("geo"), str(tmp_path)) == {"status": status}
        assert list(tmp_path.iterdir()) == []
        assert client.returned == ["sender-4"]  # the borrowed sender goes back on error too

    async def test_a_long_flood_wait_says_how_long(self, tmp_path):
        client = FakeTelegram([FloodWaitError(request=None, capture=900)])
        assert await map_preview.fetch_map_preview(client, _media("geo"), str(tmp_path)) == {
            "status": "flood",
            "seconds": 900,
        }

    async def test_a_short_flood_wait_is_slept_and_the_picture_saved(self, tmp_path, monkeypatch):
        """A 3 s FloodWait the request raises is slept here, once, and no longer ends the run."""
        slept = []

        async def fake_sleep(seconds):
            slept.append(seconds)

        monkeypatch.setattr(map_preview.asyncio, "sleep", fake_sleep)
        client = FakeTelegram([FloodWaitError(request=None, capture=3), PNG])
        result = await map_preview.fetch_map_preview(client, _media("geo"), str(tmp_path), flood_sleep_threshold=60)
        assert result["status"] == "saved"
        assert slept == [3]
        assert len(client.calls) == 2

    async def test_a_wait_over_the_threshold_is_not_slept(self, tmp_path, monkeypatch):
        slept = []

        async def fake_sleep(seconds):
            slept.append(seconds)

        monkeypatch.setattr(map_preview.asyncio, "sleep", fake_sleep)
        client = FakeTelegram([FloodWaitError(request=None, capture=90)])
        result = await map_preview.fetch_map_preview(client, _media("geo"), str(tmp_path), flood_sleep_threshold=60)
        assert result == {"status": "flood", "seconds": 90}
        assert slept == []


class TestPreviewName:
    @pytest.mark.parametrize(
        "name", ["map_0123456789abcdef.png", "map_0123456789abcdef.jpg", "/data/media/-100/map_0123456789abcdef.jpg"]
    )
    def test_a_picture_name(self, name):
        assert is_map_preview_name(name)

    @pytest.mark.parametrize(
        "name",
        [None, "", "123456.bin", "map_0123456789abcdef.webp", "map_0123456789ABCDEF.png", "x_map_0123456789abcdef.png"],
    )
    def test_anything_else(self, name):
        assert not is_map_preview_name(name)


class TestCaptureSwitch:
    def test_capture_fetching_is_on_by_default(self, monkeypatch):
        monkeypatch.delenv("FETCH_MAP_PREVIEWS", raising=False)
        assert map_preview.map_previews_on_capture() is True

    @pytest.mark.parametrize("value", ["false", "0", "no", "off"])
    def test_it_can_be_turned_off(self, monkeypatch, value):
        monkeypatch.setenv("FETCH_MAP_PREVIEWS", value)
        assert map_preview.map_previews_on_capture() is False

    @pytest.mark.parametrize("value", ["true", "1", "YES", " on "])
    def test_it_turns_on(self, monkeypatch, value):
        monkeypatch.setenv("FETCH_MAP_PREVIEWS", value)
        assert map_preview.map_previews_on_capture() is True
