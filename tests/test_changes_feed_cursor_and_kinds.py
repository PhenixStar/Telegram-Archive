"""What changed: lossless cursor paging, the media_replaced and reaction kinds,
and the one-chat filter (adapter on real SQLite, plus the /api/changes route).

Rows sharing one timestamp used to vanish at a page boundary because ``before``
is an exclusive date bound; the row ``cursor`` names a place in the feed's
total order (date, kind, keys), so a walk lists every row exactly once.
"""

import base64
import json
import os
import sys
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from src.db.adapter import DatabaseAdapter
from src.db.adapter_changes import (
    CHANGE_KIND_ORDER,
    decode_changes_cursor,
    encode_changes_cursor,
)
from src.db.base import DatabaseManager
from src.db.models import Base, Chat, MediaVersion, Message, MessageVersion, ReactionHistory

INSTANT = datetime(2026, 3, 1, 12, 0, 0)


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


def _message(chat_id, message_id, text="t", **extra):
    return Message(chat_id=chat_id, id=message_id, date=datetime(2026, 1, 1), text=text, **extra)


async def _walk(adapter, limit, **kwargs):
    """Every row of the feed, paging with next-cursor semantics."""
    seen, cursor = [], None
    for _ in range(100):
        page = await adapter.get_recent_changes(limit=limit, cursor=cursor, **kwargs)
        seen.extend(page)
        if len(page) < limit:
            return seen
        cursor = page[-1]["cursor"]
    raise AssertionError("walk did not end")


def _identity(change):
    return (change["kind"], change["chat"]["chat_id"], change["message_id"], change["cursor"])


class TestCursorPaging:
    @pytest.mark.parametrize("limit", [1, 2, 3, 7])
    async def test_rows_sharing_a_date_across_a_page_boundary_are_all_listed(self, adapter, limit):
        await _add(
            adapter,
            *(_message(-1001, i, is_deleted=1, deleted_at=INSTANT) for i in range(1, 8)),
        )
        walked = await _walk(adapter, limit)
        assert sorted(c["message_id"] for c in walked) == list(range(1, 8))
        assert len({_identity(c) for c in walked}) == 7

    @pytest.mark.parametrize("limit", [1, 2, 5])
    async def test_every_kind_at_one_instant_is_listed_once_in_kind_order(self, adapter, limit):
        await _add(
            adapter,
            _message(-1001, 1, is_deleted=1, deleted_at=INSTANT),
            _message(-1001, 2, text="now"),
            _message(-1001, 3, text="photo now"),
            _message(-1001, 4, text="liked"),
        )
        await _add(
            adapter,
            MessageVersion(
                chat_id=-1001,
                message_id=2,
                text="was",
                date=datetime(2026, 1, 1),
                change_hash="h1",
                captured_at=INSTANT,
            ),
            MediaVersion(
                chat_id=-1001,
                message_id=3,
                media_id="-1001_3_photo",
                type="photo",
                file_name="old.jpg",
                date=datetime(2026, 1, 1),
                captured_at=INSTANT,
            ),
            ReactionHistory(chat_id=-1001, message_id=4, emoji="👍", count=1, previous_count=3, observed_at=INSTANT),
        )
        walked = await _walk(adapter, limit, with_reactions=True)
        assert [c["kind"] for c in walked] == list(CHANGE_KIND_ORDER)

    async def test_one_page_and_many_pages_list_the_same_order(self, adapter):
        await _add(
            adapter, *(_message(-1001, i, is_deleted=1, deleted_at=datetime(2026, 3, 1 + i % 3)) for i in range(1, 10))
        )
        one_page = await adapter.get_recent_changes(limit=200)
        walked = await _walk(adapter, 2)
        assert [_identity(c) for c in walked] == [_identity(c) for c in one_page]

    async def test_the_old_date_cursor_still_pages(self, adapter):
        await _add(
            adapter,
            _message(-1001, 1, is_deleted=1, deleted_at=datetime(2026, 1, 1)),
            _message(-1001, 2, is_deleted=1, deleted_at=datetime(2026, 1, 10)),
        )
        first = await adapter.get_recent_changes(limit=1)
        second = await adapter.get_recent_changes(before=datetime.fromisoformat(first[0]["date"]))
        assert [c["message_id"] for c in first + second] == [2, 1]

    async def test_the_cursor_pages_through_one_chat_only(self, adapter):
        await _add(
            adapter,
            *(_message(-1001, i, is_deleted=1, deleted_at=INSTANT) for i in range(1, 4)),
            *(_message(-1002, i, is_deleted=1, deleted_at=INSTANT) for i in range(1, 4)),
        )
        walked = await _walk(adapter, 1, chat_id=-1002)
        assert {c["chat"]["chat_id"] for c in walked} == {-1002}
        assert len(walked) == 3


class TestCursorFormat:
    def test_round_trip(self):
        cursor = encode_changes_cursor(INSTANT, "deleted", (-1001, 5))
        assert decode_changes_cursor(cursor) == (INSTANT, "deleted", (-1001, 5))

    @pytest.mark.parametrize(
        "payload",
        [
            ["2026-01-01T00:00:00", "nope", [1]],
            ["2026-01-01T00:00:00", "deleted", [1]],
            ["2026-01-01T00:00:00", "edited", [True]],
            ["2026-01-01T00:00:00", "edited", [2**63]],
            [5, "edited", [1]],
            ["not a date", "edited", [1]],
        ],
    )
    def test_bad_contents_are_refused(self, payload):
        cursor = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        with pytest.raises(ValueError):
            decode_changes_cursor(cursor)

    @pytest.mark.parametrize("cursor", ["", "!!!", "a" * 600, "e30"])
    def test_garbage_is_refused(self, cursor):
        with pytest.raises(ValueError):
            decode_changes_cursor(cursor)


class TestNewKinds:
    async def test_media_replaced_carries_the_earlier_media_and_the_current_text(self, adapter):
        await _add(adapter, _message(-1001, 3, text="caption"))
        await _add(
            adapter,
            MediaVersion(
                chat_id=-1001,
                message_id=3,
                media_id="-1001_3_photo",
                type="photo",
                file_name="old.jpg",
                date=datetime(2026, 1, 1),
                captured_at=INSTANT,
            ),
        )
        [change] = await adapter.get_recent_changes()
        assert change["kind"] == "media_replaced"
        assert change["media_type"] == "photo"
        assert change["file_name"] == "old.jpg"
        assert change["text"] == "caption"
        assert change["chat"]["chat_id"] == -1001

    async def test_reactions_only_when_asked_and_only_drops(self, adapter):
        await _add(adapter, _message(-1001, 4))
        await _add(
            adapter,
            ReactionHistory(chat_id=-1001, message_id=4, emoji="🔥", count=3, previous_count=None, observed_at=INSTANT),
            ReactionHistory(
                chat_id=-1001, message_id=4, emoji="🔥", count=5, previous_count=3, observed_at=datetime(2026, 3, 2)
            ),
            ReactionHistory(
                chat_id=-1001, message_id=4, emoji="🔥", count=2, previous_count=5, observed_at=datetime(2026, 3, 3)
            ),
        )
        assert await adapter.get_recent_changes() == []
        [change] = await adapter.get_recent_changes(with_reactions=True)
        assert change["kind"] == "reaction"
        assert (change["emoji"], change["count"], change["count_before"], change["count_after"]) == ("🔥", 3, 5, 2)

    async def test_allowed_chat_ids_restricts_the_new_kinds(self, adapter):
        await _add(adapter, _message(-1001, 1), _message(-1002, 1))
        await _add(
            adapter,
            MediaVersion(chat_id=-1001, message_id=1, media_id="a", type="photo", date=INSTANT, captured_at=INSTANT),
            MediaVersion(chat_id=-1002, message_id=1, media_id="b", type="photo", date=INSTANT, captured_at=INSTANT),
            ReactionHistory(chat_id=-1001, message_id=1, emoji="x", count=0, previous_count=1, observed_at=INSTANT),
            ReactionHistory(chat_id=-1002, message_id=1, emoji="x", count=0, previous_count=1, observed_at=INSTANT),
        )
        changes = await adapter.get_recent_changes(allowed_chat_ids={-1002}, with_reactions=True)
        assert {c["chat"]["chat_id"] for c in changes} == {-1002}
        assert {c["kind"] for c in changes} == {"media_replaced", "reaction"}


# ---------------------------------------------------------------------------
# /api/changes
# ---------------------------------------------------------------------------


@pytest.fixture
def changes_client():
    import src.web.dependencies as deps
    import src.web.main as main_mod
    import src.web.routes_changes as routes_changes
    from src.web.dependencies import UserContext

    db = AsyncMock()
    db.get_recent_changes = AsyncMock(return_value=[])
    deps.db = db
    deps.config = main_mod.config
    main_mod.db = db
    app = main_mod.app

    def set_user(user):
        app.dependency_overrides[routes_changes.require_auth] = lambda: user

    client = TestClient(app, raise_server_exceptions=False)
    try:
        yield client, db, set_user, UserContext
    finally:
        app.dependency_overrides.pop(routes_changes.require_auth, None)


class TestChangesEndpoint:
    def test_cursor_is_decoded_and_forwarded(self, changes_client):
        client, db, set_user, UserContext = changes_client
        set_user(UserContext(username="m", role="master", allowed_chat_ids=None))
        cursor = encode_changes_cursor(INSTANT, "edited", (9,))
        resp = client.get("/api/changes", params={"cursor": cursor})
        assert resp.status_code == 200
        assert db.get_recent_changes.call_args.kwargs["cursor"] == (INSTANT, "edited", (9,))
        assert resp.headers["cache-control"] == "private, no-store"

    def test_a_malformed_cursor_is_a_400(self, changes_client):
        client, db, set_user, UserContext = changes_client
        set_user(UserContext(username="m", role="master", allowed_chat_ids=None))
        assert client.get("/api/changes", params={"cursor": "garbage!"}).status_code == 400
        db.get_recent_changes.assert_not_called()

    def test_next_cursor_only_on_a_full_page(self, changes_client):
        client, db, set_user, UserContext = changes_client
        set_user(UserContext(username="m", role="master", allowed_chat_ids=None))
        db.get_recent_changes = AsyncMock(
            return_value=[{"kind": "deleted", "date": "2026-01-01T00:00:00", "cursor": "c1", "chat": {}}]
        )
        import src.web.dependencies as deps

        deps.db = db
        assert client.get("/api/changes?limit=1").json()["next_cursor"] == "c1"
        body = client.get("/api/changes?limit=2").json()
        assert body["next_cursor"] is None and body["next_before"] is None

    def test_chat_filter_and_reactions_are_forwarded(self, changes_client):
        client, db, set_user, UserContext = changes_client
        set_user(UserContext(username="v", role="viewer", allowed_chat_ids={-1001}))
        resp = client.get("/api/changes?chat_id=-1001&reactions=true")
        assert resp.status_code == 200
        kwargs = db.get_recent_changes.call_args.kwargs
        assert kwargs["chat_id"] == -1001
        assert kwargs["with_reactions"] is True
        assert kwargs["allowed_chat_ids"] == {-1001}

    def test_a_chat_outside_the_entitlement_is_403(self, changes_client):
        client, db, set_user, UserContext = changes_client
        set_user(UserContext(username="v", role="viewer", allowed_chat_ids={-1001}))
        assert client.get("/api/changes?chat_id=-1002").status_code == 403
        db.get_recent_changes.assert_not_called()
