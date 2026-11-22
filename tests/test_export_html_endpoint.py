"""The viewer's ``format=html`` chat export and the archive walk behind it.

A real SQLite archive and a real media folder: the ZIP the route streams, the
fork's permission rules on it (no-download logins, restricted viewers), the
``_shared`` dedup links it copies the bytes of, and the refused parameters.
JSON and CSV keep their own path.
"""

import io
import json
import os
import sys
import zipfile
from datetime import datetime

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from src import export_html
from src.db.adapter import DatabaseAdapter
from src.db.base import DatabaseManager
from src.db.models import Base, Chat, Media, Message, Reaction

TOP = "ChatExport_Chat A"
PHOTO = b"\xff\xd8\xff" + b"p" * 2048
VOICE = b"OggS" + b"v" * 4096


@pytest_asyncio.fixture
async def adapter():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    db_manager = DatabaseManager.__new__(DatabaseManager)
    db_manager.engine = engine
    db_manager.database_url = "sqlite+aiosqlite://"
    db_manager._is_sqlite = True
    db_manager.async_session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    db = DatabaseAdapter(db_manager)
    async with db_manager.async_session_factory() as session:
        session.add(Chat(id=-1001, type="channel", title="Chat A", username="chat_a"))
        session.add(Chat(id=-1002, type="group", title="Chat B"))
        await session.commit()
    yield db
    await engine.dispose()


async def _add(adapter, *rows):
    async with adapter.db_manager.async_session_factory() as session:
        session.add_all(rows)
        await session.commit()


def _msg(message_id, *, chat_id=-1001, day=1, **extra):
    return Message(
        chat_id=chat_id,
        id=message_id,
        date=datetime(2026, 3, day, 9, 0),
        created_at=datetime(2026, 3, day, 9, 0),
        text=extra.pop("text", f"message {message_id}"),
        **extra,
    )


def _media(message_id, media_type, file_path, *, chat_id=-1001, **extra):
    return Media(
        id=f"{chat_id}_{message_id}_{media_type}",
        chat_id=chat_id,
        message_id=message_id,
        type=media_type,
        file_path=file_path,
        file_name=os.path.basename(file_path),
        downloaded=extra.pop("downloaded", 1),
        **extra,
    )


@pytest.fixture
def media_root(tmp_path):
    """A media folder laid out as the fork stores it: chat folders, and ``_shared`` blobs behind links."""
    root = tmp_path / "media"
    (root / "-1001").mkdir(parents=True)
    (root / "_shared" / "ab").mkdir(parents=True)
    (root / "_shared" / "ab" / "abcd_voice.ogg").write_bytes(VOICE)
    # The chat folder holds a relative link into the dedup store, as migrate_shared_media writes it.
    os.symlink("../_shared/ab/abcd_voice.ogg", root / "-1001" / "11_voice.ogg")
    (root / "-1001" / "10_photo.jpg").write_bytes(PHOTO)
    (root / "-1001" / "12_big.mp4").write_bytes(b"\0" * (2 * 1024 * 1024))
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"not archive media")
    os.symlink(outside, root / "-1001" / "13_escape.pdf")
    return root


@pytest.fixture
def viewer(adapter, media_root, monkeypatch):
    import src.web.dependencies as deps
    import src.web.main as main_mod
    import src.web.routes_chat as routes_chat
    from src.web.dependencies import UserContext

    deps.db = adapter
    deps.config = main_mod.config
    main_mod.db = adapter
    monkeypatch.setattr(deps, "_media_root", media_root.resolve())
    app = main_mod.app

    def set_user(user):
        app.dependency_overrides[routes_chat.require_auth] = lambda: user

    set_user(UserContext(username="m", role="master", allowed_chat_ids=None))
    client = TestClient(app, raise_server_exceptions=False)
    try:
        yield client, set_user, UserContext
    finally:
        app.dependency_overrides.pop(routes_chat.require_auth, None)


async def _seed(adapter):
    await _add(
        adapter,
        _msg(10, text="look", raw_data=json.dumps({"entities": [{"type": "bold", "offset": 0, "length": 4}]})),
        _msg(11, text=None, reply_to_msg_id=10, reply_to_text="look", ocr_text="[Voice 4s, en, opt=0123456789ab] hi"),
        _msg(12, text="clip", day=2, is_pinned=1),
        _msg(13, text="escape", day=2),
        _msg(
            14,
            text=None,
            day=2,
            raw_data=json.dumps(
                {
                    "poll": {
                        "question": "Lunch?",
                        "answers": [{"text": "Yes", "option": "AA=="}],
                        "results": {"total_voters": 3, "results": [{"option": "AA==", "voters": 3}]},
                    }
                }
            ),
        ),
    )
    await _add(
        adapter,
        _media(10, "photo", "/data/backups/media/-1001/10_photo.jpg", mime_type="image/jpeg"),
        _media(11, "voice", "-1001/11_voice.ogg", mime_type="audio/ogg", duration=4),
        _media(12, "video", "-1001/12_big.mp4", mime_type="video/mp4"),
        _media(13, "document", "-1001/13_escape.pdf", mime_type="application/pdf"),
        Reaction(chat_id=-1001, message_id=10, emoji="👍", count=2),
        Reaction(chat_id=-1001, message_id=10, emoji="👍", count=1),
        Reaction(chat_id=-1001, message_id=10, emoji="🔥", count=1, removed_at=datetime(2026, 3, 2)),
    )


def _zip(response) -> zipfile.ZipFile:
    assert response.status_code == 200, response.text
    return zipfile.ZipFile(io.BytesIO(response.content))


def _page(archive: zipfile.ZipFile, name: str = "messages.html") -> str:
    return archive.read(f"{TOP}/{name}").decode("utf-8")


class TestHtmlExport:
    async def test_a_text_only_export_is_a_streamed_zip_attachment(self, adapter, viewer):
        await _seed(adapter)
        client, _, _ = viewer
        response = client.get("/api/chats/-1001/export?format=html")
        assert response.headers["content-type"] == "application/zip"
        assert response.headers["content-disposition"] == "attachment; filename*=UTF-8''Chat%20A_export.zip"
        assert response.headers["cache-control"] == "private, no-store"
        archive = _zip(response)
        assert archive.testzip() is None
        names = set(archive.namelist())
        assert {f"{TOP}/messages.html", f"{TOP}/index.html", f"{TOP}/css/style.css"} <= names
        # No media asked for: no file is copied, each is drawn as not included.
        assert not [n for n in names if "/photos/" in n or "/voice_messages/" in n]
        assert "Not included in this export" in _page(archive)
        assert "Media included: none (text only)." in archive.read(f"{TOP}/index.html").decode()

    async def test_messages_carry_what_the_archive_kept(self, adapter, viewer):
        await _seed(adapter)
        client, _, _ = viewer
        page = _page(_zip(client.get("/api/chats/-1001/export?format=html")))
        assert "<strong>look</strong>" in page
        # Live reactions summed per emoji; the one taken back is not shown.
        assert "👍 3" in page and "🔥" not in page
        assert 'href="messages.html#go_to_message10"' in page
        assert '<div class="transcript details">hi</div>' in page
        assert '<span class="pinned">Pinned</span>' in page
        assert "Lunch?" in page and "Poll · 3 votes" in page

    async def test_selected_media_is_copied_with_its_real_bytes(self, adapter, viewer):
        await _seed(adapter)
        client, _, _ = viewer
        archive = _zip(client.get("/api/chats/-1001/export?format=html&media=photo,voice,video,file&max_file_mb=1"))
        assert archive.read(f"{TOP}/photos/10_1.jpg") == PHOTO
        # The chat folder's entry is a link into _shared: the ZIP holds the blob's bytes, as a regular file.
        voice = archive.getinfo(f"{TOP}/voice_messages/11_1.ogg")
        assert archive.read(voice) == VOICE
        assert (voice.external_attr >> 16) & 0o170000 == 0o100000
        page = _page(archive)
        assert '<img class="photo"' in page and "<audio controls" in page
        index = archive.read(f"{TOP}/index.html").decode()
        assert "Files up to 1 MB" in index and "2 files copied" in index

    async def test_a_file_over_the_limit_or_outside_the_media_root_is_left_out(self, adapter, viewer):
        await _seed(adapter)
        client, _, _ = viewer
        archive = _zip(client.get("/api/chats/-1001/export?format=html&media=video,file&max_file_mb=1"))
        names = archive.namelist()
        assert not [n for n in names if "/video_files/" in n or "/files/" in n]
        page = _page(archive)
        assert "Larger than the 1 MB limit of this export" in page
        # A link out of the media root is never followed.
        assert "Missing from the archive&#x27;s storage" in page
        assert b"not archive media" not in b"".join(archive.read(n) for n in names)

    async def test_a_pending_download_is_said_to_be_one(self, adapter, viewer):
        await _add(adapter, _msg(20), _media(20, "photo", "-1001/20.jpg", downloaded=0))
        client, _, _ = viewer
        page = _page(_zip(client.get("/api/chats/-1001/export?format=html&media=photo")))
        assert "Not downloaded to the archive" in page

    async def test_a_windowed_export_says_so(self, adapter, viewer):
        await _seed(adapter)
        client, _, _ = viewer
        archive = _zip(client.get("/api/chats/-1001/export?format=html&date_from=2026-03-02T00:00:00"))
        page = _page(archive)
        assert "go_to_message12" in page and "go_to_message10" not in page
        index = archive.read(f"{TOP}/index.html").decode()
        assert "Filtered export, not the full history." in index and "date_from: 2026-03-02T00:00:00" in index


class TestPermissions:
    async def test_a_login_without_downloads_gets_no_html_export(self, adapter, viewer):
        await _seed(adapter)
        client, set_user, UserContext = viewer
        set_user(UserContext(username="v", role="viewer", allowed_chat_ids=None, no_download=True))
        response = client.get("/api/chats/-1001/export?format=html&media=photo")
        assert response.status_code == 403
        assert response.json()["detail"] == "Downloads disabled for this account"

    async def test_a_restricted_viewer_exports_only_its_chats(self, adapter, viewer):
        await _seed(adapter)
        client, set_user, UserContext = viewer
        set_user(UserContext(username="v", role="viewer", allowed_chat_ids={-1002}))
        assert client.get("/api/chats/-1001/export?format=html").status_code == 403
        set_user(UserContext(username="v", role="viewer", allowed_chat_ids={-1001}))
        # Its own chat, media and all: the _shared blob behind its voice note comes along.
        archive = _zip(client.get("/api/chats/-1001/export?format=html&media=voice"))
        assert archive.read(f"{TOP}/voice_messages/11_1.ogg") == VOICE


class TestRefusedParameters:
    @pytest.mark.parametrize(
        ("query", "detail"),
        [
            ("format=xml", "Invalid format. Use 'json', 'csv' or 'html'"),
            ("format=html&media=photo,bogus", "Unknown media type 'bogus'"),
            ("format=html&max_file_mb=0", "max_file_mb must be a whole number from 1 to 3900"),
            ("format=html&max_file_mb=3901", "max_file_mb must be a whole number from 1 to 3900"),
            ("format=html&max_file_mb=1.5", "max_file_mb must be a whole number from 1 to 3900"),
            ("format=html&players=maybe", "players must be true or false"),
            ("media=photo", "media, max_file_mb and players apply to format=html only"),
            ("format=csv&players=false", "media, max_file_mb and players apply to format=html only"),
        ],
    )
    def test_each_bad_value_is_a_400(self, viewer, query, detail):
        client, _, _ = viewer
        response = client.get(f"/api/chats/-1001/export?{query}")
        assert response.status_code == 400
        assert response.json()["detail"].startswith(detail)

    def test_a_missing_chat_is_a_404(self, viewer):
        client, _, _ = viewer
        assert client.get("/api/chats/-1999/export?format=html").status_code == 404


class TestJsonAndCsvKeepTheirPath:
    async def test_json_is_the_shared_stream(self, adapter, viewer):
        await _seed(adapter)
        client, _, _ = viewer
        response = client.get("/api/chats/-1001/export?date_to=2026-03-01T23:59:59")
        assert response.headers["content-type"] == "application/json; charset=utf-8"
        data = json.loads(response.text)
        assert list(data) == ["chat", "filters", "messages", "message_versions"]
        assert data["chat"] == {"id": -1001, "type": "channel", "title": "Chat A", "username": "chat_a"}
        assert data["filters"] == {"date_from": None, "date_to": "2026-03-01T23:59:59"}
        assert [m["id"] for m in data["messages"]] == [10, 11]
        # No stored path leaves the archive through JSON.
        assert "file_path" not in data["messages"][0]["media"][0]


class TestResolveMediaSource:
    def test_a_stored_absolute_path_of_another_root_is_anchored(self, media_root):
        resolved = export_html.resolve_media_source("/old/place/media/-1001/10_photo.jpg", media_root)
        assert resolved == (media_root / "-1001" / "10_photo.jpg").resolve()

    def test_a_shared_link_resolves_to_the_blob(self, media_root):
        resolved = export_html.resolve_media_source("-1001/11_voice.ogg", media_root)
        assert resolved == (media_root / "_shared" / "ab" / "abcd_voice.ogg").resolve()

    @pytest.mark.parametrize("stored", ["-1001/13_escape.pdf", "../secret.txt", "-1001/none.jpg", "", None])
    def test_anything_unreadable_or_outside_is_none(self, media_root, stored):
        assert export_html.resolve_media_source(stored, media_root) is None

    def test_no_media_root_is_none(self):
        assert export_html.resolve_media_source("-1001/10_photo.jpg", None) is None


class TestParseHtmlOptions:
    def test_defaults(self):
        options = export_html.parse_html_options(None, None, None)
        assert options == export_html.HtmlExportOptions(media=frozenset(), max_file_bytes=50 * 1024 * 1024, players=True)

    def test_values(self):
        options = export_html.parse_html_options("photo, voice", "3900", "FALSE")
        assert options.media == {"photo", "voice"} and options.max_file_bytes == 3900 * 1024 * 1024
        assert options.players is False


class TestTranscriptsOfTheWorker:
    def test_only_a_worker_transcript_under_a_sound_media(self):
        voice = [{"media_id": "v", "type": "voice"}]
        assert export_html._transcripts("[Voice 3s, en] hello", voice) == [{"media_id": "v", "text": "hello"}]
        # OCR text of a photo shares the column: it is no transcript.
        assert export_html._transcripts("scanned words", voice) == []
        assert export_html._transcripts("[transcription_failed]", voice) == []
        assert export_html._transcripts("[Voice 3s] hello", [{"media_id": "p", "type": "photo"}]) == []
