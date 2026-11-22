"""Both chat exports: deleted/edited marks, every kept version, media lists,
and ``changed_since`` (real SQLite for the adapter; the viewer route and the
CLI exporter on top of it).
"""

import csv
import io
import json
import os
import sys
from datetime import datetime

import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from src.db.adapter import DatabaseAdapter
from src.db.adapter_changes import parse_utc_timestamp
from src.db.base import DatabaseManager
from src.db.models import (
    Base,
    Chat,
    Media,
    MediaVersion,
    Message,
    MessageSnapshot,
    MessageVersion,
    ReactionHistory,
)
from src.export_backup import BackupExporter

OLD = datetime(2025, 1, 1)
SINCE = datetime(2026, 6, 1)
AFTER = datetime(2026, 6, 2)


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
        session.add(Chat(id=-1001, type="channel", title="Chat A"))
        session.add(Chat(id=-1002, type="group", title="Chat B"))
        await session.commit()
    yield db
    await engine.dispose()


async def _add(adapter, *rows):
    async with adapter.db_manager.async_session_factory() as session:
        session.add_all(rows)
        await session.commit()


def _msg(chat_id, message_id, *, date=OLD, created_at=OLD, **extra):
    return Message(chat_id=chat_id, id=message_id, date=date, created_at=created_at, text=f"m{message_id}", **extra)


async def _viewer_export(adapter, chat_id=-1001, **kwargs):
    return [m async for m in adapter.iter_messages_for_export_with_history(chat_id, **kwargs)]


async def _seed_edited_voice(adapter):
    """Message 7: text edited once and its voice note replaced by the same edit."""
    await _add(adapter, _msg(-1001, 7, edit_date=datetime(2025, 1, 3)))
    await _add(
        adapter,
        Media(
            id="-1001_7_voice_v1",
            chat_id=-1001,
            message_id=7,
            type="voice",
            file_name="second.ogg",
            file_path="/media/second.ogg",
            file_size=9,
            mime_type="audio/ogg",
            duration=9,
            downloaded=1,
        ),
        MessageVersion(
            chat_id=-1001,
            message_id=7,
            text="first",
            date=datetime(2025, 1, 1),
            change_hash="a",
            captured_at=datetime(2025, 1, 3),
            source="listener",
        ),
        MediaVersion(
            chat_id=-1001,
            message_id=7,
            media_id="-1001_7_voice",
            type="voice",
            file_name="first.ogg",
            file_path="/media/first.ogg",
            duration=7,
            date=datetime(2025, 1, 1),
            captured_at=datetime(2025, 1, 3),
        ),
        # Earlier media with no text version of its date: its own entry.
        MediaVersion(
            chat_id=-1001,
            message_id=7,
            media_id="-1001_7_voice_v0",
            type="voice",
            file_name="zero.ogg",
            date=datetime(2024, 12, 1),
            captured_at=datetime(2025, 1, 1),
        ),
    )


class TestKeptHistory:
    async def test_viewer_export_marks_deleted_and_edited_with_every_version(self, adapter):
        await _seed_edited_voice(adapter)
        await _add(adapter, _msg(-1001, 8, is_deleted=1, deleted_at=datetime(2025, 2, 1)))
        by_id = {m["id"]: m for m in await _viewer_export(adapter)}

        edited = by_id[7]
        assert edited["is_deleted"] is False and edited["deleted_at"] is None
        assert edited["edit_date"] == "2025-01-03T00:00:00"
        assert [m["media_id"] for m in edited["media"]] == ["-1001_7_voice_v1"]
        assert "file_path" not in edited["media"][0]
        zero, first = edited["versions"]
        assert zero == {
            "text": None,
            "date": "2024-12-01T00:00:00",
            "captured_at": "2025-01-01T00:00:00",
            "source": None,
            "entities": None,
            "rich_message": None,
            "media": [zero["media"][0]],
            "media_only": True,
        }
        assert first["text"] == "first" and first["source"] == "listener"
        assert [m["media_id"] for m in first["media"]] == ["-1001_7_voice"]
        assert "media_only" not in first

        deleted = by_id[8]
        assert deleted["is_deleted"] is True
        assert deleted["deleted_at"] == "2025-02-01T00:00:00"
        assert deleted["media"] == [] and deleted["versions"] == []

    async def test_with_file_adds_the_path_for_an_export_that_copies_files(self, adapter):
        await _seed_edited_voice(adapter)
        [message] = await _viewer_export(adapter, with_file=True)
        assert message["media"][0]["file_path"] == "/media/second.ogg"
        assert message["media"][0]["downloaded"] is True
        assert message["versions"][1]["media"][0]["file_path"] == "/media/first.ogg"

    async def test_a_windowed_export_keeps_versions_dated_outside_the_window(self, adapter):
        await _add(adapter, _msg(-1001, 1, date=datetime(2026, 1, 15)))
        await _add(
            adapter,
            MessageVersion(
                chat_id=-1001,
                message_id=1,
                text="before window",
                date=datetime(2025, 12, 1),
                change_hash="x",
                captured_at=datetime(2026, 1, 16),
            ),
        )
        [message] = await _viewer_export(adapter, date_from=datetime(2026, 1, 1), date_to=datetime(2026, 1, 31))
        assert [v["text"] for v in message["versions"]] == ["before window"]

    async def test_batches_keep_every_message_once_and_in_order(self, adapter):
        await _add(adapter, *(_msg(-1001, i, date=datetime(2026, 1, 1)) for i in range(1, 12)))
        await _add(
            adapter,
            *(Media(id=f"m{i}", chat_id=-1001, message_id=i, type="photo") for i in range(1, 12)),
        )
        messages = await _viewer_export(adapter, batch_size=4)
        assert [m["id"] for m in messages] == list(range(1, 12))
        assert all(m["media"][0]["media_id"] == f"m{m['id']}" for m in messages)

    async def test_the_same_message_id_in_two_chats_keeps_its_own_media(self, adapter):
        await _add(adapter, _msg(-1001, 5), _msg(-1002, 5))
        await _add(
            adapter,
            Media(id="a5", chat_id=-1001, message_id=5, type="photo"),
            Media(id="b5", chat_id=-1002, message_id=5, type="video"),
        )
        messages, _flat = await adapter.get_messages_for_backup_export()
        assert {(m["chat_id"], m["media"][0]["media_id"]) for m in messages} == {(-1001, "a5"), (-1002, "b5")}

    async def test_reads_per_batch_not_per_message(self, adapter):
        await _add(adapter, *(_msg(-1001, i) for i in range(1, 51)))
        statements = []

        def count(conn, cursor, statement, *args):
            statements.append(statement)

        event.listen(adapter.db_manager.engine.sync_engine, "before_cursor_execute", count)
        try:
            await _viewer_export(adapter, batch_size=100)
        finally:
            event.remove(adapter.db_manager.engine.sync_engine, "before_cursor_execute", count)
        # BEGIN, the messages page, then media, versions and earlier media.
        assert len(statements) <= 6


class TestChangedSince:
    async def _seed(self, adapter):
        await _add(
            adapter,
            _msg(-1001, 1),  # untouched
            _msg(-1001, 2, created_at=AFTER),  # stored after
            _msg(-1001, 3, is_deleted=1, deleted_at=AFTER),
            _msg(-1001, 4),
            _msg(-1001, 5),
            _msg(-1001, 6),
            _msg(-1001, 7),
            _msg(-1002, 8, created_at=AFTER),  # other chat
        )
        await _add(
            adapter,
            MessageVersion(chat_id=-1001, message_id=4, text="old", date=OLD, change_hash="v4", captured_at=AFTER),
            MessageVersion(
                chat_id=-1001, message_id=1, text="old1", date=OLD, change_hash="v1", captured_at=datetime(2025, 6, 1)
            ),
            MediaVersion(chat_id=-1001, message_id=5, media_id="x5", type="photo", date=OLD, captured_at=AFTER),
            MessageSnapshot(chat_id=-1001, message_id=6, kind="poll", payload="{}", observed_at=AFTER),
            ReactionHistory(chat_id=-1001, message_id=7, emoji="👍", count=2, previous_count=1, observed_at=AFTER),
        )

    async def test_viewer_export_keeps_exactly_the_changed_messages(self, adapter):
        await self._seed(adapter)
        messages = await _viewer_export(adapter, changed_since=SINCE)
        assert [m["id"] for m in messages] == [2, 3, 4, 5, 6, 7]

    async def test_without_a_chat_it_spans_every_chat(self, adapter):
        await self._seed(adapter)
        messages, flat = await adapter.get_messages_for_backup_export(changed_since=SINCE)
        assert sorted((m["chat_id"], m["id"]) for m in messages) == [(-1002, 8)] + [(-1001, i) for i in range(2, 8)]
        # The flat list keeps only versions of exported messages.
        assert [(v["chat_id"], v["message_id"]) for v in flat] == [(-1001, 4)]

    async def test_each_selected_message_carries_its_whole_history(self, adapter):
        await self._seed(adapter)
        await _add(
            adapter,
            MessageVersion(
                chat_id=-1001,
                message_id=4,
                text="older",
                date=datetime(2024, 1, 1),
                change_hash="v4b",
                captured_at=datetime(2024, 1, 2),
            ),
        )
        by_id = {m["id"]: m for m in await _viewer_export(adapter, changed_since=SINCE)}
        assert [v["text"] for v in by_id[4]["versions"]] == ["older", "old"]

    async def test_it_narrows_the_date_window_rather_than_widening_it(self, adapter):
        await self._seed(adapter)
        await _add(adapter, _msg(-1001, 9, date=datetime(2026, 7, 1), created_at=AFTER))
        messages = await _viewer_export(adapter, changed_since=SINCE, date_from=datetime(2026, 1, 1))
        assert [m["id"] for m in messages] == [9]

    async def test_a_string_bound_is_refused(self, adapter):
        with pytest.raises(TypeError):
            adapter._changed_since_condition("2026-06-01")


class TestParseUtcTimestamp:
    @pytest.mark.parametrize(
        "value",
        ["2026-06-01T02:00:00+02:00", "2026-06-01T00:00:00Z", "2026-06-01 00:00:00", "2026-06-01T00:00:00"],
    )
    def test_every_iso_form_lands_on_the_same_naive_utc_instant(self, value):
        assert parse_utc_timestamp(value) == datetime(2026, 6, 1)

    def test_a_bare_date_is_its_midnight(self):
        assert parse_utc_timestamp("2026-06-01") == datetime(2026, 6, 1)

    @pytest.mark.parametrize("value", ["", "  ", "yesterday", "2026-13-01"])
    def test_anything_else_is_refused(self, value):
        with pytest.raises(ValueError):
            parse_utc_timestamp(value)


class TestCommandExport:
    async def test_the_file_has_history_media_and_the_flat_list(self, adapter, tmp_path):
        await _seed_edited_voice(adapter)
        out = tmp_path / "out.json"
        await BackupExporter(adapter).export_to_json(str(out))
        data = json.loads(out.read_text())
        [message] = data["messages"]
        assert message["media"][0]["media_id"] == "-1001_7_voice_v1"
        assert [v["text"] for v in message["versions"]] == [None, "first"]
        assert [v["text"] for v in data["message_versions"]] == ["first"]
        assert data["statistics"]["total_message_versions"] == 1
        assert data["statistics"]["total_kept_versions"] == 2
        assert data["statistics"]["total_media"] == 1
        assert data["filters"]["changed_since"] is None

    async def test_changed_since_reaches_the_file_and_its_filters(self, adapter, tmp_path):
        await _add(adapter, _msg(-1001, 1), _msg(-1001, 2, created_at=AFTER))
        out = tmp_path / "out.json"
        await BackupExporter(adapter).export_to_json(str(out), changed_since="2026-06-01T02:00:00+02:00")
        data = json.loads(out.read_text())
        assert [m["id"] for m in data["messages"]] == [2]
        assert data["filters"]["changed_since"] == "2026-06-01T00:00:00"

    async def test_a_bad_timestamp_fails_before_writing(self, adapter, tmp_path):
        out = tmp_path / "out.json"
        with pytest.raises(ValueError, match="Invalid --changed-since"):
            await BackupExporter(adapter).export_to_json(str(out), changed_since="")
        assert not out.exists()


# ---------------------------------------------------------------------------
# Viewer route on the real adapter
# ---------------------------------------------------------------------------


@pytest.fixture
def viewer(adapter):
    import src.web.dependencies as deps
    import src.web.main as main_mod
    import src.web.routes_chat as routes_chat
    from src.web.dependencies import UserContext

    deps.db = adapter
    deps.config = main_mod.config
    main_mod.db = adapter
    app = main_mod.app

    def set_user(user):
        app.dependency_overrides[routes_chat.require_auth] = lambda: user

    set_user(UserContext(username="m", role="master", allowed_chat_ids=None))
    client = TestClient(app, raise_server_exceptions=False)
    try:
        yield client, set_user, UserContext
    finally:
        app.dependency_overrides.pop(routes_chat.require_auth, None)


class TestViewerRoute:
    async def test_json_carries_history_and_the_flat_list(self, adapter, viewer):
        await _seed_edited_voice(adapter)
        client, _, _ = viewer
        data = json.loads(client.get("/api/chats/-1001/export").text)
        [message] = data["messages"]
        assert message["media"][0]["media_id"] == "-1001_7_voice_v1"
        assert len(message["versions"]) == 2
        assert [v["text"] for v in data["message_versions"]] == ["first"]

    async def test_changed_since_selects_and_is_recorded(self, adapter, viewer):
        await _add(adapter, _msg(-1001, 1), _msg(-1001, 2, created_at=AFTER))
        await _add(
            adapter,
            MessageVersion(chat_id=-1001, message_id=1, text="x", date=OLD, change_hash="q", captured_at=OLD),
        )
        client, _, _ = viewer
        data = json.loads(client.get("/api/chats/-1001/export?changed_since=2026-06-01").text)
        assert [m["id"] for m in data["messages"]] == [2]
        assert data["filters"]["changed_since"] == "2026-06-01T00:00:00"
        # Message 1 was not exported, so its version leaves the flat list too.
        assert data["message_versions"] == []

    async def test_a_bad_timestamp_is_a_400(self, viewer):
        client, _, _ = viewer
        assert client.get("/api/chats/-1001/export?changed_since=soon").status_code == 400

    async def test_the_acl_is_unchanged(self, viewer):
        client, set_user, UserContext = viewer
        set_user(UserContext(username="v", role="viewer", allowed_chat_ids={-1002}))
        assert client.get("/api/chats/-1001/export?changed_since=2026-06-01").status_code == 403

    async def test_csv_keeps_its_columns_and_adds_the_kept_ones(self, adapter, viewer):
        await _seed_edited_voice(adapter)
        await _add(
            adapter,
            Media(id="-1001_7_doc", chat_id=-1001, message_id=7, type="document", file_path="/media/doc.pdf"),
            _msg(-1001, 8, is_deleted=1, deleted_at=datetime(2025, 2, 1)),
        )
        client, _, _ = viewer
        rows = list(csv.reader(io.StringIO(client.get("/api/chats/-1001/export?format=csv").text)))
        assert rows[0][:6] == ["id", "date", "sender_name", "text", "media_type", "media_file"]
        assert rows[0][6:] == ["media_id", "is_deleted", "deleted_at", "edit_date", "earlier_versions"]
        body = rows[1:]
        # One row per current media of message 7, one media-less row for 8.
        assert [(r[0], r[5]) for r in body] == [("7", "/media/second.ogg"), ("7", "/media/doc.pdf"), ("8", "")]
        assert body[0][10] == "2"
        assert body[2][7:9] == ["1", "2025-02-01T00:00:00"]
