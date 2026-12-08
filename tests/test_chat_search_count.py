"""The chat search count: the size of exactly the list the messages route pages.

``count_messages_for_search`` and ``get_messages_paginated`` share one WHERE builder, so
these tests page the real list to its end and compare the count with every filter the
viewer sends. The route keeps the messages route's access rule: a restricted viewer
cannot count, and so cannot step through hits, in a chat they cannot open.
"""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from src.db.adapter import DatabaseAdapter
from src.db.base import DatabaseManager
from src.web import dependencies as deps
from src.web.dependencies import UserContext
from src.web.routes_chat import count_chat_search, get_messages, search_messages_global

CHAT = 100
OTHER = 200


@pytest.fixture
async def adapter(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'telegram_archive.db'}")
    await manager.init()
    try:
        db = DatabaseAdapter(manager)
        rows = [
            (1, CHAT, "hello world", None),
            (2, CHAT, "Hello again", None),
            (3, CHAT, "nothing here", None),
            (4, CHAT, "hello in a topic", 7),
            (5, CHAT, "price 1,234.50", None),
            (6, CHAT, "say HELLO loudly", None),
            (7, OTHER, "hello from another chat", None),
        ]
        for i, (msg_id, chat_id, text, topic) in enumerate(rows):
            await db.insert_message(
                {
                    "id": msg_id,
                    "chat_id": chat_id,
                    "date": datetime(2026, 1, 1, 10, i),
                    "text": text,
                    "reply_to_top_id": topic,
                }
            )
        await db.mark_message_deleted(CHAT, 6, datetime(2026, 1, 2, 9, 0))
        yield db
    finally:
        await manager.close()


async def _all_pages(db: DatabaseAdapter, **filters) -> list[int]:
    ids: list[int] = []
    offset = 0
    while True:
        page = await db.get_messages_paginated(CHAT, limit=2, offset=offset, **filters)
        ids.extend(m["id"] for m in page)
        if len(page) < 2:
            return ids
        offset += 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filters",
    [
        {"search": "hello"},
        {"search": "HELLO"},
        {"search": "1234"},
        {"search": "hello", "topic_id": 7},
        {"search": "hello", "topic_id": 1},
        {"search": "hello", "deleted_only": True},
        {"search": "hello", "date_from": datetime(2026, 1, 1, 10, 1), "date_to": datetime(2026, 1, 1, 10, 3)},
        {"search": "no such words"},
        {},
    ],
)
async def test_the_count_is_the_number_of_rows_the_pages_return(adapter, filters) -> None:
    pages = await _all_pages(adapter, **filters)
    assert len(pages) == len(set(pages))
    assert await adapter.count_messages_for_search(CHAT, **filters) == len(pages)


@pytest.mark.asyncio
async def test_the_count_stays_inside_its_chat(adapter) -> None:
    assert await adapter.count_messages_for_search(CHAT, search="hello") == 4
    assert await adapter.count_messages_for_search(OTHER, search="hello") == 1


def _restricted() -> UserContext:
    return UserContext(username="viewer", role="viewer", allowed_chat_ids={OTHER})


@pytest.mark.asyncio
async def test_a_restricted_viewer_cannot_count_hits_in_a_chat_they_cannot_see() -> None:
    db = SimpleNamespace(count_messages_for_search=AsyncMock(return_value=4))
    config = SimpleNamespace(display_chat_ids=set())
    with patch.object(deps, "db", db), patch.object(deps, "config", config):
        with pytest.raises(HTTPException) as denied:
            await count_chat_search(CHAT, user=_restricted(), search="hello")
        assert denied.value.status_code == 403
        db.count_messages_for_search.assert_not_awaited()

        allowed = await count_chat_search(OTHER, user=_restricted(), search="hello")
        assert allowed == {"count": 4}
        db.count_messages_for_search.assert_awaited_once()
        assert db.count_messages_for_search.await_args.args == (OTHER,)


@pytest.mark.asyncio
async def test_the_display_filter_binds_a_master_too() -> None:
    db = SimpleNamespace(count_messages_for_search=AsyncMock(return_value=1))
    config = SimpleNamespace(display_chat_ids={OTHER})
    master = UserContext(username="owner", role="master")
    with patch.object(deps, "db", db), patch.object(deps, "config", config):
        with pytest.raises(HTTPException) as denied:
            await count_chat_search(CHAT, user=master, search="hello")
        assert denied.value.status_code == 403


@pytest.mark.asyncio
async def test_the_route_passes_every_filter_through(adapter) -> None:
    config = SimpleNamespace(display_chat_ids=set())
    master = UserContext(username="owner", role="master")
    with patch.object(deps, "db", adapter), patch.object(deps, "config", config):
        answer = await count_chat_search(
            CHAT,
            user=master,
            search="hello",
            date_from="2026-01-01T10:01:00",
            date_to=None,
            topic_id=None,
            deleted_only=False,
            edited_only=False,
        )
        assert answer == {"count": 3}, "rows 2, 4 and 6 are on or after 10:01"
        assert await count_chat_search(CHAT, user=master, search="hello", deleted_only=True) == {"count": 1}
        with pytest.raises(HTTPException) as bad:
            await count_chat_search(CHAT, user=master, search="x" * 501)
        assert bad.value.status_code == 400


@pytest.mark.asyncio
async def test_the_unindexed_search_total_counts_every_hit_not_the_page(adapter) -> None:
    config = SimpleNamespace(display_chat_ids=set())
    master = UserContext(username="owner", role="master")
    unindexed = patch.object(adapter, "get_fts_status", AsyncMock(return_value=None))
    with patch.object(deps, "db", adapter), patch.object(deps, "config", config), unindexed:
        answer = await search_messages_global("hello", chat_id=CHAT, limit=1, offset=0, user=master)
    assert len(answer["results"]) == 1
    assert answer["total"] == 4

    restricted = _restricted()
    unindexed = patch.object(adapter, "get_fts_status", AsyncMock(return_value=None))
    denial = pytest.raises(HTTPException)
    with patch.object(deps, "db", adapter), patch.object(deps, "config", config), unindexed, denial as denied:
        await search_messages_global("hello", chat_id=CHAT, limit=1, offset=0, user=restricted)
    assert denied.value.status_code == 403


@pytest.mark.asyncio
async def test_a_restricted_viewer_cannot_step_through_hits_in_a_chat_they_cannot_see() -> None:
    # Stepping past the loaded hits pages the messages route with the search text.
    db = SimpleNamespace(get_messages_paginated=AsyncMock(return_value=[]))
    config = SimpleNamespace(display_chat_ids=set())
    with patch.object(deps, "db", db), patch.object(deps, "config", config):
        with pytest.raises(HTTPException) as denied:
            await get_messages(CHAT, user=_restricted(), limit=200, offset=200, search="hello")
        assert denied.value.status_code == 403
        db.get_messages_paginated.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_indexed_count_is_the_number_of_indexed_hits(adapter) -> None:
    await adapter.init_fts()
    await adapter.rebuild_fts_index()
    hits = await adapter.search_messages_fts("hello", CHAT, None, limit=50, offset=0)
    assert hits, "the index answers"
    assert await adapter.count_fts_matches("hello", CHAT, None) == len(hits)
    everywhere = await adapter.search_messages_fts("hello", None, None, limit=50, offset=0)
    assert await adapter.count_fts_matches("hello", None, None) == len(everywhere)
    only_other = await adapter.count_fts_matches("hello", None, {OTHER})
    assert only_other == 1, "the viewer's chats bound the count as they bind the hits"


def test_the_count_route_is_the_one_that_answers_its_path() -> None:
    from starlette.routing import Match

    from src.web.routes_changes import router as changes_router
    from src.web.routes_chat import router as chat_router
    from src.web.routes_media import router as media_router

    scope = {"type": "http", "method": "GET", "path": "/api/chats/100/messages/search-count"}
    matched = [
        route.endpoint
        for router in (chat_router, changes_router, media_router)
        for route in router.routes
        if route.matches(scope)[0] == Match.FULL
    ]
    assert matched == [count_chat_search]
