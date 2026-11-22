"""``telegram-archive export-chat``: one chat as the viewer's JSON or HTML export, without the viewer.

The command writes the bytes the viewer's download has (the JSON stream is
shared), refuses what the route refuses, never leaves a partial file under
the real name and never replaces a file without ``--force``. ``export``
keeps working as it did.
"""

import io
import json
import os
import sys
import zipfile
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.__main__ import create_parser
from src.db.adapter import DatabaseAdapter
from src.db.base import DatabaseManager
from src.db.models import Base, Chat, Media, Message
from src.export_backup import export_chat_to_file, parse_chat_export_window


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
        session.add_all(
            [
                Chat(id=-1001, type="channel", title="Chat A", username="Chat_A"),
                Chat(id=-1002, type="group", title="Twin 1", username="twin"),
                Chat(id=-1003, type="group", title="Twin 2", username="TWIN"),
            ]
        )
        session.add_all(
            [
                Message(chat_id=-1001, id=1, date=datetime(2026, 3, 1, 9), text="first"),
                Message(chat_id=-1001, id=2, date=datetime(2026, 3, 2, 9), text="second"),
            ]
        )
        await session.commit()
        session.add(
            Media(
                id="-1001_2_photo",
                chat_id=-1001,
                message_id=2,
                type="photo",
                file_path="-1001/2_photo.jpg",
                file_name="2_photo.jpg",
                downloaded=1,
            )
        )
        await session.commit()
    yield db
    await engine.dispose()


@pytest.fixture
def media_root(tmp_path):
    root = tmp_path / "media"
    (root / "-1001").mkdir(parents=True)
    (root / "-1001" / "2_photo.jpg").write_bytes(b"photo-bytes")
    return root


def _args(*argv):
    return create_parser().parse_args(["export-chat", *argv])


async def _run(adapter, media_root, *argv) -> int:
    return await export_chat_to_file(adapter, _args(*argv), media_root=media_root, tz=UTC)


class TestJson:
    async def test_writes_the_viewer_json_under_the_viewer_name(self, adapter, media_root, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert await _run(adapter, media_root, "--chat=-1001") == 0
        data = json.loads((tmp_path / "Chat A_export.json").read_text(encoding="utf-8"))
        assert data["chat"]["id"] == -1001
        assert [m["id"] for m in data["messages"]] == [1, 2]
        assert "filters" not in data
        assert not [p for p in tmp_path.iterdir() if p.name.endswith(".part")]

    async def test_the_same_bytes_as_the_viewer(self, adapter, media_root, tmp_path):
        from src import export_html

        chat = await adapter.get_chat_by_id(-1001)
        window = parse_chat_export_window("2026-03-02", None, None)
        viewer = "".join([piece async for piece in export_html.iter_chat_json(adapter, chat, window)])
        out = tmp_path / "out.json"
        assert await _run(adapter, media_root, "--chat=-1001", "--from", "2026-03-02", "-o", str(out)) == 0
        assert out.read_text(encoding="utf-8") == viewer
        assert json.loads(viewer)["filters"] == {"date_from": "2026-03-02", "date_to": None}

    async def test_a_bare_to_date_includes_that_whole_day(self, adapter, media_root, tmp_path):
        out = tmp_path / "out.json"
        assert await _run(adapter, media_root, "--chat=-1001", "--to", "2026-03-01", "-o", str(out)) == 0
        assert [m["id"] for m in json.loads(out.read_text())["messages"]] == [1]

    async def test_dash_writes_json_to_stdout(self, adapter, media_root, capsysbinary):
        assert await _run(adapter, media_root, "--chat", "@chat_a", "-o", "-") == 0
        assert json.loads(capsysbinary.readouterr().out)["chat"]["title"] == "Chat A"


class TestHtml:
    async def test_writes_the_zip_with_the_media_asked_for(self, adapter, media_root, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        code = await _run(adapter, media_root, "--chat=-1001", "--format", "html", "--media", "photo")
        assert code == 0
        archive = zipfile.ZipFile(io.BytesIO((tmp_path / "Chat A_export.zip").read_bytes()))
        assert archive.read("ChatExport_Chat A/photos/2_1.jpg") == b"photo-bytes"
        assert "go_to_message1" in archive.read("ChatExport_Chat A/messages.html").decode()

    async def test_without_a_media_folder_media_is_drawn_as_missing(self, adapter, tmp_path):
        out = tmp_path / "x.zip"
        code = await export_chat_to_file(
            adapter, _args("--chat=-1001", "--format", "html", "--media", "photo", "-o", str(out)), media_root=None, tz=UTC
        )
        assert code == 0
        page = zipfile.ZipFile(out).read("ChatExport_Chat A/messages.html").decode()
        assert "Missing from the archive" in page


class TestRefusals:
    @pytest.mark.parametrize(
        "argv",
        [
            ("--format", "html", "--media", "bogus"),
            ("--format", "html", "--max-file-mb", "0"),
            ("--media", "photo"),
            ("--no-players",),
            ("--from", "soon"),
            ("--from", "2026-03-03", "--to", "2026-03-01"),
            ("--changed-since", "later"),
            ("--format", "html", "-o", "-"),
        ],
    )
    async def test_a_bad_argument_exits_2_and_writes_nothing(self, adapter, media_root, tmp_path, monkeypatch, argv):
        monkeypatch.chdir(tmp_path)
        assert await _run(adapter, media_root, "--chat=-1001", *argv) == 2
        assert list(tmp_path.iterdir()) == [media_root.parent / "media"]

    async def test_an_unknown_chat_exits_1(self, adapter, media_root):
        assert await _run(adapter, media_root, "--chat=-1999") == 1
        assert await _run(adapter, media_root, "--chat", "@nobody") == 1
        assert await _run(adapter, media_root, "--chat", "not-a-chat") == 1

    async def test_a_username_two_chats_hold_is_refused(self, adapter, media_root):
        assert await _run(adapter, media_root, "--chat", "@twin") == 2

    async def test_an_existing_file_is_kept_unless_forced(self, adapter, media_root, tmp_path):
        out = tmp_path / "out.json"
        out.write_text("keep me")
        assert await _run(adapter, media_root, "--chat=-1001", "-o", str(out)) == 2
        assert out.read_text() == "keep me"
        assert await _run(adapter, media_root, "--chat=-1001", "-o", str(out), "--force") == 0
        assert json.loads(out.read_text())["chat"]["id"] == -1001

    async def test_a_failed_export_leaves_no_file(self, adapter, media_root, tmp_path, monkeypatch):
        from src import export_html

        async def broken(*_args, **_kwargs):
            yield "{"
            raise RuntimeError("database went away")

        monkeypatch.setattr(export_html, "iter_chat_json", broken)
        out = tmp_path / "out.json"
        with pytest.raises(RuntimeError):
            await _run(adapter, media_root, "--chat=-1001", "-o", str(out))
        assert not out.exists()
        assert not [p for p in tmp_path.iterdir() if p.name.endswith(".part")]


class TestParser:
    def test_export_is_unchanged(self):
        args = create_parser().parse_args(["export", "-o", "all.json", "-c", "-1001", "-s", "2026-01-01"])
        assert (args.command, args.output, args.chat_id, args.start_date) == ("export", "all.json", -1001, "2026-01-01")

    def test_export_chat_defaults(self):
        args = _args("--chat=-1001")
        assert args.export_format == "json" and args.media is None and args.output is None
        assert args.no_players is False and args.force is False

    def test_main_dispatches_export_chat(self, monkeypatch):
        import src.__main__ as main_mod
        import src.export_backup as export_backup

        seen = {}

        async def fake(args):
            seen["chat"] = args.chat
            return 0

        monkeypatch.setattr(export_backup, "run_export_chat", fake)
        monkeypatch.setattr(sys, "argv", ["telegram-archive", "export-chat", "--chat=-1001"])
        assert main_mod.main() == 0
        assert seen == {"chat": "-1001"}
