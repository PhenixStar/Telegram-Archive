"""Custom (premium) emoji: ids noted, files fetched once, served, and drawn.

Port of upstream #563 adapted to the fork: one archive (no account_id), the
table is migration 028, the helpers live in ``src/db/adapter_media.py`` (the
viewer image has no telethon), and text emoji ids reach the browser through
``/api/chats/{id}/custom-emoji`` instead of rewritten message payloads.
Demo data only.
"""

import importlib.util
import json
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select
from telethon.errors import FloodWaitError

from src import custom_emoji as ce
from src.db.adapter import DatabaseAdapter
from src.db.adapter_media import (
    custom_emoji_file_name,
    custom_emoji_ids_from_entities,
    custom_emoji_offsets,
    custom_emoji_reaction_id,
)
from src.db.base import DatabaseManager
from src.db.models import Chat, CustomEmoji, Message, MessageVersion, Reaction
from src.message_utils import serialize_message_entity

CHAT = -1001
MSG = 10
# Above 2**53: a JSON number would lose its last digits in a browser.
BIG = 5368324170671202286
OTHER = 5368324170671202287

_VERSIONS = Path(__file__).resolve().parent.parent / "alembic" / "versions"


def _load_migration():
    spec = importlib.util.spec_from_file_location("m028", _VERSIONS / "20261123_028_add_custom_emoji.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
async def adapter(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'emoji.db'}")
    await manager.init()
    db = DatabaseAdapter(manager)
    async with manager.async_session_factory() as session:
        session.add(Chat(id=CHAT, type="channel", title="c"))
        session.add(Message(id=MSG, chat_id=CHAT, date=datetime(2026, 1, 1), text="hi"))
        await session.commit()
    try:
        yield db
    finally:
        await manager.close()


async def _rows(db):
    async with db.db_manager.async_session_factory() as session:
        return {r.document_id: r for r in (await session.execute(select(CustomEmoji))).scalars().all()}


# ---------------------------------------------------------------- helpers


class MessageEntityCustomEmoji:
    def __init__(self, offset, length, document_id):
        self.offset, self.length, self.document_id = offset, length, document_id


class TestHelpers:
    def test_entity_keeps_its_document_id(self):
        assert serialize_message_entity(MessageEntityCustomEmoji(3, 2, BIG)) == {
            "type": "custom_emoji",
            "offset": 3,
            "length": 2,
            "document_id": BIG,
        }

    def test_reaction_id_parses_only_custom_digits(self):
        assert custom_emoji_reaction_id(f"custom_{BIG}") == BIG
        for value in ("👍", "custom_", "custom_x1", f"custom_{2**63}", "custom_0", None, 5):
            assert custom_emoji_reaction_id(value) is None

    def test_offsets_and_ids_from_entities(self):
        entities = [
            {"type": "bold", "offset": 0, "length": 2},
            {"type": "custom_emoji", "offset": 3, "length": 2, "document_id": BIG},
            {"type": "custom_emoji", "offset": 6, "length": 2, "document_id": True},
            {"type": "custom_emoji", "offset": 9, "length": 2},
        ]
        assert custom_emoji_offsets(entities) == {3: BIG}
        assert custom_emoji_ids_from_entities(entities) == {BIG}
        assert custom_emoji_ids_from_entities("not a list") == set()

    def test_file_name_by_kind(self):
        assert custom_emoji_file_name(BIG, "image/webp") == f"{BIG}.webp"
        assert custom_emoji_file_name(BIG, "application/x-tgsticker") == f"{BIG}.tgs"
        assert custom_emoji_file_name(BIG, "VIDEO/WEBM") == f"{BIG}.webm"
        assert custom_emoji_file_name(BIG, "image/png") is None
        assert custom_emoji_file_name(-1, "image/webp") is None

    def test_message_ids_come_from_raw_data_entities(self):
        rows = [
            {"raw_data": {"entities": [{"type": "custom_emoji", "offset": 0, "length": 2, "document_id": BIG}]}},
            {"raw_data": {}},
            {"raw_data": "{}"},
        ]
        assert ce.message_custom_emoji_ids(rows) == {BIG}

    def test_document_meta(self):
        doc = SimpleNamespace(
            mime_type="IMAGE/WEBP",
            size=1200,
            attributes=[
                type("DocumentAttributeImageSize", (), {"w": 100, "h": 100})(),
                type("DocumentAttributeCustomEmoji", (), {"alt": "🔥", "text_color": True})(),
            ],
        )
        assert ce.document_meta(doc) == {
            "mime_type": "image/webp",
            "size": 1200,
            "width": 100,
            "height": 100,
            "alt": "🔥",
            "text_color": 1,
        }


# ---------------------------------------------------------------- migration


class TestMigration028:
    def test_chain(self):
        m = _load_migration()
        assert m.revision == "028"
        assert m.down_revision == "026"

    def test_creates_the_table_idempotently_and_downgrades(self):
        m = _load_migration()
        engine = sa.create_engine("sqlite://")
        with engine.connect() as conn:
            conn.execute(sa.text("CREATE TABLE reactions (id INTEGER PRIMARY KEY, emoji VARCHAR(50))"))
            conn.execute(sa.text(f"INSERT INTO reactions (emoji) VALUES ('custom_{BIG}')"))
            for _ in range(2):
                with Operations.context(MigrationContext.configure(conn)):
                    m.upgrade()
            columns = {c["name"] for c in sa.inspect(conn).get_columns("custom_emoji")}
            assert {"document_id", "file_name", "alt", "text_color", "downloaded", "skip_reason", "attempts"} <= columns
            # CREATE TABLE only: nothing is seeded.
            assert conn.execute(sa.text("SELECT COUNT(*) FROM custom_emoji")).scalar_one() == 0
            with Operations.context(MigrationContext.configure(conn)):
                m.downgrade()
            assert "custom_emoji" not in sa.inspect(conn).get_table_names()


# ---------------------------------------------------------------- adapter


class TestAdapter:
    async def test_note_adds_each_id_once(self, adapter):
        assert await adapter.note_custom_emoji([BIG, OTHER, BIG]) == 2
        assert await adapter.note_custom_emoji([BIG]) == 0
        assert await adapter.note_custom_emoji([]) == 0
        assert set(await _rows(adapter)) == {BIG, OTHER}

    async def test_reconcile_notes_custom_reactions_and_keeps_them_distinct(self, adapter):
        rows = [
            {"emoji": f"custom_{BIG}", "user_id": None, "count": 2},
            {"emoji": f"custom_{OTHER}", "user_id": None, "count": 1},
            {"emoji": "👍", "user_id": None, "count": 1},
        ]
        assert await adapter.reconcile_reactions(MSG, CHAT, rows) == "reconciled"
        assert set(await _rows(adapter)) == {BIG, OTHER}
        stored = {r["emoji"]: r["count"] for r in await adapter.get_reactions(MSG, CHAT)}
        assert stored == {f"custom_{BIG}": 2, f"custom_{OTHER}": 1, "👍": 1}

    async def test_attempts_cap_with_a_reason(self, adapter):
        await adapter.note_custom_emoji([BIG])
        assert await adapter.get_pending_custom_emoji(10, 3) == [BIG]
        assert not await adapter.count_custom_emoji_attempt(BIG, "unavailable", 3)
        assert not await adapter.count_custom_emoji_attempt(BIG, "unavailable", 3)
        assert await adapter.count_custom_emoji_attempt(BIG, "unavailable", 3)
        assert (await _rows(adapter))[BIG].skip_reason == "unavailable"
        assert await adapter.get_pending_custom_emoji(10, 3) == []
        assert await adapter.count_pending_custom_emoji(3) == 0
        # An unknown id counts nothing.
        assert not await adapter.count_custom_emoji_attempt(OTHER, "failed", 3)

    async def test_message_lookup_gives_exact_ids_by_offset(self, adapter):
        raw = {"raw_text": "a 🔥", "entities": [{"type": "custom_emoji", "offset": 2, "length": 2, "document_id": BIG}]}
        async with adapter.db_manager.async_session_factory() as session:
            session.add(Message(id=MSG + 1, chat_id=CHAT, date=datetime(2026, 1, 1), text="a 🔥", raw_data=json.dumps(raw)))
            await session.commit()
        assert await adapter.get_message_custom_emoji(CHAT, [MSG, MSG + 1]) == {MSG + 1: {2: BIG}}
        assert await adapter.get_message_custom_emoji(CHAT + 1, [MSG + 1]) == {}

    async def test_collect_stored_runs_once(self, adapter):
        entities = [{"type": "custom_emoji", "offset": 0, "length": 2, "document_id": OTHER}]
        async with adapter.db_manager.async_session_factory() as session:
            session.add(Reaction(message_id=MSG, chat_id=CHAT, emoji=f"custom_{BIG}", count=1))
            session.add(Reaction(message_id=MSG, chat_id=CHAT, emoji="custom_x", count=1))
            session.add(
                MessageVersion(
                    chat_id=CHAT,
                    message_id=MSG,
                    text="x",
                    entities=json.dumps(entities),
                    change_hash="h",
                    date=datetime(2026, 1, 1),
                )
            )
            await session.commit()
        assert await adapter.get_stored_custom_emoji_ids() == {BIG, OTHER}
        assert await ce.collect_stored_custom_emoji(adapter) == 2
        assert await adapter.get_metadata(ce.CUSTOM_EMOJI_COLLECTED_KEY) == "1"
        async with adapter.db_manager.async_session_factory() as session:
            session.add(Reaction(message_id=MSG, chat_id=CHAT, emoji="custom_77", count=1))
            await session.commit()
        assert await ce.collect_stored_custom_emoji(adapter) == 0
        assert 77 not in await _rows(adapter)


# ---------------------------------------------------------------- fetch


def _doc(document_id, mime="image/webp", size=4):
    return type("Document", (), {"id": document_id, "mime_type": mime, "size": size, "attributes": []})()


class FakeClient:
    """Answers GetCustomEmojiDocumentsRequest from ``docs`` and writes ``payload`` on download."""

    def __init__(self, docs, payload=b"WEBP"):
        self.docs = docs
        self.payload = payload
        self.requests: list[list[int]] = []
        self.downloads = 0

    async def __call__(self, request):
        self.requests.append(list(request.document_id))
        return [self.docs[i] for i in request.document_id if i in self.docs]

    async def download_media(self, doc, file):
        self.downloads += 1
        with open(file, "wb") as handle:
            handle.write(self.payload)
        return file


async def _call(fn, *args, call_timeout=None, **kwargs):
    return await fn(*args, **kwargs)


class TestFetch:
    async def test_saves_once_and_never_fetches_again(self, adapter, tmp_path):
        await adapter.note_custom_emoji([BIG])
        client = FakeClient({BIG: _doc(BIG)})
        counts = await ce.fetch_custom_emoji(client, adapter, str(tmp_path), call=_call)
        assert counts["saved"] == 1
        path = tmp_path / "_emoji" / f"{BIG}.webp"
        assert path.read_bytes() == b"WEBP"
        assert not [p for p in os.listdir(tmp_path / "_emoji") if p.endswith(".part")]
        row = (await _rows(adapter))[BIG]
        assert (row.downloaded, row.file_name) == (1, f"{BIG}.webp")
        again = await ce.fetch_custom_emoji(client, adapter, str(tmp_path), call=_call)
        assert again["asked"] == 0
        assert client.requests == [[BIG]] and client.downloads == 1

    async def test_an_existing_file_is_marked_not_rewritten(self, adapter, tmp_path):
        await adapter.note_custom_emoji([BIG])
        (tmp_path / "_emoji").mkdir()
        (tmp_path / "_emoji" / f"{BIG}.webp").write_bytes(b"KEEP")
        client = FakeClient({BIG: _doc(BIG)})
        counts = await ce.fetch_custom_emoji(client, adapter, str(tmp_path), call=_call)
        assert counts["present"] == 1 and client.downloads == 0
        assert (tmp_path / "_emoji" / f"{BIG}.webp").read_bytes() == b"KEEP"

    async def test_left_out_ids_cap_after_three_runs(self, adapter, tmp_path):
        await adapter.note_custom_emoji([BIG])
        client = FakeClient({})
        for _ in range(3):
            await ce.fetch_custom_emoji(client, adapter, str(tmp_path), call=_call)
        assert (await _rows(adapter))[BIG].skip_reason == "unavailable"
        await ce.fetch_custom_emoji(client, adapter, str(tmp_path), call=_call)
        assert len(client.requests) == 3

    async def test_unsupported_and_short_files(self, adapter, tmp_path):
        await adapter.note_custom_emoji([BIG, OTHER])
        client = FakeClient({BIG: _doc(BIG, mime="image/png"), OTHER: _doc(OTHER, size=100)})
        counts = await ce.fetch_custom_emoji(client, adapter, str(tmp_path), call=_call)
        assert counts["unsupported"] == 1
        rows = await _rows(adapter)
        assert rows[BIG].skip_reason == "unsupported"
        # Four bytes of a declared hundred: unfinished, nothing kept, one attempt.
        assert rows[OTHER].downloaded == 0 and rows[OTHER].attempts == 1
        assert os.listdir(tmp_path / "_emoji") == []

    async def test_batches_of_one_hundred(self, adapter, tmp_path, monkeypatch):
        monkeypatch.setattr(ce, "CUSTOM_EMOJI_PAUSE_SECONDS", 0)
        ids = list(range(1, 151))
        await adapter.note_custom_emoji(ids)
        client = FakeClient({i: _doc(i) for i in ids})
        counts = await ce.fetch_custom_emoji(client, adapter, str(tmp_path), call=_call)
        assert [len(r) for r in client.requests] == [100, 50]
        assert counts["saved"] == 150

    async def test_a_flood_wait_defers_without_counting_attempts(self, adapter, tmp_path):
        await adapter.note_custom_emoji([BIG])

        async def flooding(fn, *args, **kwargs):
            error = FloodWaitError(request=None)
            error.seconds = 900
            raise error

        counts = await ce.fetch_custom_emoji(FakeClient({}), adapter, str(tmp_path), call=flooding)
        assert counts["flood_wait_seconds"] == 900 and counts["deferred"] == 1
        assert (await _rows(adapter))[BIG].attempts == 0

    async def test_fresh_only_skips_ids_already_tried(self, adapter, tmp_path):
        await adapter.note_custom_emoji([BIG])
        await adapter.count_custom_emoji_attempt(BIG, "failed", 3)
        client = FakeClient({BIG: _doc(BIG)})
        counts = await ce.fetch_custom_emoji(client, adapter, str(tmp_path), call=_call, fresh_only=True)
        assert counts["asked"] == 0 and client.requests == []

    async def test_never_raises(self, tmp_path):
        db = AsyncMock()
        db.get_pending_custom_emoji.side_effect = RuntimeError("db down")
        counts = await ce.fetch_custom_emoji(FakeClient({}), db, str(tmp_path), call=_call)
        assert counts["asked"] == 0

    async def test_note_message_never_raises(self):
        db = AsyncMock()
        db.note_custom_emoji.side_effect = RuntimeError("db down")
        message = {"raw_data": {"entities": [{"type": "custom_emoji", "offset": 0, "length": 2, "document_id": BIG}]}}
        await ce.note_message_custom_emoji(db, [message])
        db.note_custom_emoji.assert_awaited_once_with({BIG})


# ---------------------------------------------------------------- routes


@pytest.fixture
def emoji_client(tmp_path):
    from fastapi.testclient import TestClient

    import src.web.dependencies as deps
    import src.web.main as main_mod
    from src.web.dependencies import UserContext, require_auth

    db = AsyncMock()
    db.get_custom_emoji = AsyncMock(
        return_value={
            BIG: {"document_id": BIG, "file_name": f"{BIG}.webp", "alt": "🔥", "text_color": 0, "downloaded": 1},
            OTHER: {"document_id": OTHER, "file_name": None, "alt": None, "text_color": 0, "downloaded": 0},
        }
    )
    db.get_message_custom_emoji = AsyncMock(return_value={MSG: {2: BIG}})
    saved = (deps.db, deps._media_root, main_mod.db)
    deps.db = db
    deps.config = main_mod.config
    main_mod.db = db
    deps._media_root = tmp_path.resolve()
    (tmp_path / "_emoji").mkdir()
    (tmp_path / "_emoji" / f"{BIG}.webp").write_bytes(b"RIFF")
    app = main_mod.app

    def set_user(**kwargs):
        app.dependency_overrides[require_auth] = lambda: UserContext(username="u", **kwargs)

    set_user(role="master", allowed_chat_ids=None)
    try:
        yield TestClient(app, raise_server_exceptions=False), db, set_user
    finally:
        app.dependency_overrides.pop(require_auth, None)
        deps.db, deps._media_root, main_mod.db = saved


class TestRoutes:
    def test_info_keys_are_strings(self, emoji_client):
        client, _, _ = emoji_client
        resp = client.get(f"/api/custom-emoji?ids={BIG},{OTHER}")
        assert resp.status_code == 200
        assert resp.json() == {
            str(BIG): {"kind": "image", "alt": "🔥", "text_color": False, "ready": True},
            str(OTHER): {"kind": None, "alt": None, "text_color": False, "ready": False},
        }

    @pytest.mark.parametrize("ids", ["", "x", "1,,2", str(2**63), ",".join(["1"] * 101)])
    def test_info_rejects_bad_ids(self, emoji_client, ids):
        client, _, _ = emoji_client
        assert client.get(f"/api/custom-emoji?ids={ids}").status_code == 400

    def test_a_login_with_no_chat_is_refused(self, emoji_client):
        client, _, set_user = emoji_client
        set_user(role="viewer", allowed_chat_ids=set())
        assert client.get(f"/api/custom-emoji?ids={BIG}").status_code == 403
        assert client.get(f"/media/emoji/{BIG}").status_code == 403

    def test_message_lookup_gives_string_ids(self, emoji_client):
        client, db, _ = emoji_client
        resp = client.get(f"/api/chats/{CHAT}/custom-emoji?message_ids={MSG},{MSG + 1}")
        assert resp.status_code == 200
        body = resp.json()
        assert body["messages"] == {str(MSG): {"2": str(BIG)}}
        assert body["emoji"][str(BIG)]["ready"] is True
        db.get_message_custom_emoji.assert_awaited_once_with(CHAT, [MSG, MSG + 1])

    def test_message_lookup_respects_the_chat_acl(self, emoji_client):
        client, _, set_user = emoji_client
        set_user(role="viewer", allowed_chat_ids={CHAT - 1})
        assert client.get(f"/api/chats/{CHAT}/custom-emoji?message_ids={MSG}").status_code == 403

    def test_serves_the_file_with_a_long_cache(self, emoji_client):
        client, _, _ = emoji_client
        resp = client.get(f"/media/emoji/{BIG}")
        assert resp.status_code == 200
        assert resp.content == b"RIFF"
        assert resp.headers["content-type"] == "image/webp"
        assert "immutable" in resp.headers["cache-control"]

    def test_a_restricted_viewer_gets_the_file(self, emoji_client):
        client, _, set_user = emoji_client
        set_user(role="viewer", allowed_chat_ids={CHAT})
        assert client.get(f"/media/emoji/{BIG}").status_code == 200

    @pytest.mark.parametrize("document_id", [str(OTHER), "abc", str(2**63), "1"])
    def test_not_downloaded_or_bad_ids_are_not_found(self, emoji_client, document_id):
        client, _, _ = emoji_client
        assert client.get(f"/media/emoji/{document_id}").status_code == 404

    def test_a_row_naming_another_ids_file_is_not_served(self, emoji_client):
        client, db, _ = emoji_client
        db.get_custom_emoji.return_value = {
            OTHER: {"document_id": OTHER, "file_name": f"{BIG}.webp", "downloaded": 1},
        }
        assert client.get(f"/media/emoji/{OTHER}").status_code == 404
