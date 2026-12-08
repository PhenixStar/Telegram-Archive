"""The tag view's total: counted on the first page with the rows' own predicate and chat
restriction, so "1 of N" and the steps through it describe exactly the hits a viewer may see.
"""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from src.db.adapter import DatabaseAdapter
from src.db.base import DatabaseManager
from src.db.models import Chat
from src.web import dependencies as deps
from src.web.dependencies import UserContext
from src.web.routes_changes import search_tag

A = -1001
B = -1002


@pytest.fixture
async def adapter(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'telegram_archive.db'}")
    await manager.init()
    try:
        db = DatabaseAdapter(manager)
        async with manager.async_session_factory() as session:
            session.add(Chat(id=A, type="channel", title="Chat A"))
            session.add(Chat(id=B, type="group", title="Chat B"))
            await session.commit()
        n = 0
        for chat_id, texts in (
            (A, ["#tag one", "#tag two", "#taglonger", "#tag three"]),
            (B, ["#tag in B", "#TAG b2"]),
        ):
            for text in texts:
                n += 1
                await db.insert_message(
                    {
                        "id": n,
                        "chat_id": chat_id,
                        "date": datetime(2026, 1, 1, 10, n),
                        "text": text,
                        "reply_to_top_id": 5,
                    }
                )
        yield db
    finally:
        await manager.close()


async def _all_ids(db: DatabaseAdapter, **kwargs) -> list[int]:
    ids, offset = [], 0
    while True:
        page = await db.search_messages_by_tag("#tag", limit=2, offset=offset, **kwargs)
        ids.extend(row["id"] for row in page["results"])
        if not page["has_more"]:
            return ids
        offset += 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"allowed_chat_ids": None},
        {"allowed_chat_ids": {A}},
        {"allowed_chat_ids": None, "chat_id": B},
        {"allowed_chat_ids": {B}, "chat_id": A},
    ],
)
async def test_the_first_page_total_is_every_hit_the_pages_return(adapter, kwargs) -> None:
    first = await adapter.search_messages_by_tag("#tag", limit=2, offset=0, **kwargs)
    assert first["total"] == len(await _all_ids(adapter, **kwargs))
    assert first["total_capped"] is False


@pytest.mark.asyncio
async def test_a_restricted_viewer_counts_only_entitled_chats(adapter) -> None:
    everyone = await adapter.search_messages_by_tag("#tag", allowed_chat_ids=None)
    restricted = await adapter.search_messages_by_tag("#tag", allowed_chat_ids={A})
    assert everyone["total"] == 5
    assert restricted["total"] == 3
    assert {row["chat_id"] for row in restricted["results"]} == {A}


@pytest.mark.asyncio
async def test_later_pages_answer_none_and_rows_carry_their_topic(adapter) -> None:
    later = await adapter.search_messages_by_tag("#tag", allowed_chat_ids=None, limit=2, offset=2)
    assert later["total"] is None and later["total_capped"] is None
    assert later["results"][0]["reply_to_top_id"] == 5


@pytest.mark.asyncio
async def test_the_total_does_not_depend_on_the_page_size_at_the_cap(adapter) -> None:
    small = await adapter.search_messages_by_tag("#tag", allowed_chat_ids=None, limit=1, scan_cap=3)
    large = await adapter.search_messages_by_tag("#tag", allowed_chat_ids=None, limit=50, scan_cap=3)
    assert small["total"] == large["total"] == 3, "the cap reads three rows, whatever the page size"
    assert small["total_capped"] is True and large["total_capped"] is True
    assert large["truncated"] is True, "the cap cut the scan short with no more page to offer"


def _restricted() -> UserContext:
    return UserContext(username="viewer", role="viewer", allowed_chat_ids={B})


@pytest.mark.asyncio
async def test_a_restricted_viewer_cannot_count_or_step_tags_in_a_chat_they_cannot_see() -> None:
    db = SimpleNamespace(search_messages_by_tag=AsyncMock(return_value={"results": [], "has_more": False}))
    config = SimpleNamespace(display_chat_ids=set())
    with patch.object(deps, "db", db), patch.object(deps, "config", config):
        for offset in (0, 50):
            with pytest.raises(HTTPException) as denied:
                await search_tag("#tag", user=_restricted(), scope="chat", chat_id=A, limit=50, offset=offset)
            assert denied.value.status_code == 403
        db.search_messages_by_tag.assert_not_awaited()

        await search_tag("#tag", user=_restricted(), scope="all", chat_id=None, limit=50, offset=0)
        assert db.search_messages_by_tag.await_args.kwargs["allowed_chat_ids"] == {B}


@pytest.mark.asyncio
async def test_the_route_returns_the_total_with_the_first_page(adapter) -> None:
    config = SimpleNamespace(display_chat_ids=set())
    with patch.object(deps, "db", adapter), patch.object(deps, "config", config):
        payload = await search_tag("#tag", user=_restricted(), scope="all", chat_id=None, limit=1, offset=0)
    assert payload["total"] == 2
    assert payload["total_capped"] is False
    assert len(payload["results"]) == 1
