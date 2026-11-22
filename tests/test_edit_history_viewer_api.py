"""The viewer's side of edit, reaction and snapshot history: the read queries and routes.

Port of upstream #511 (edited_only and the chat's edited count), #521/#527
(versions with their formatting and replaced media, earlier media served from
its own route), #519/#533 (reactions taken back on every row) and #536 (later
poll and preview states on a jump too), adapted to the fork's chat-id routes
and per-chat access checks.
"""

import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from src.db.adapter import DatabaseAdapter
from src.db.base import DatabaseManager
from src.db.models import Chat, Message, MessageSnapshot, MessageVersion
from src.web import dependencies as deps
from src.web.dependencies import UserContext
from src.web.routes_chat import get_message_context, get_message_versions, get_messages
from src.web.routes_media import serve_media_version

CHAT = -1001
OTHER_CHAT = -1002
SENT = datetime(2026, 9, 30, 8, 0)


def _version(message_id: int, text: str, date: datetime, **extra) -> MessageVersion:
    return MessageVersion(
        chat_id=CHAT, message_id=message_id, text=text, date=date, change_hash=f"h{message_id}{text}", **extra
    )


@pytest.fixture
async def adapter(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'history.db'}")
    await manager.init()
    db = DatabaseAdapter(manager)
    async with manager.async_session_factory() as session:
        session.add(Chat(id=CHAT, type="channel", title="c"))
        session.add(Chat(id=OTHER_CHAT, type="channel", title="o"))
        # 1 plain; 2 marked edited; 3 a hidden (reaction-only) edit; 4 unmarked but a version kept;
        # 5 a hidden edit with a version kept (still edited); 6 in another chat, marked edited.
        session.add(Message(id=1, chat_id=CHAT, date=SENT, text="plain"))
        session.add(Message(id=2, chat_id=CHAT, date=SENT, text="b", edit_date=SENT, edit_hide=0))
        session.add(Message(id=3, chat_id=CHAT, date=SENT, text="c", edit_date=SENT, edit_hide=1))
        session.add(Message(id=4, chat_id=CHAT, date=SENT, text="d"))
        session.add(Message(id=5, chat_id=CHAT, date=SENT, text="e", edit_date=SENT, edit_hide=1))
        session.add(Message(id=6, chat_id=OTHER_CHAT, date=SENT, text="f", edit_date=SENT))
        session.add(_version(4, "d before", SENT))
        session.add(_version(5, "e before", SENT))
        session.add(_version(5, "e first", datetime(2026, 9, 30, 7, 59)))
        session.add(MessageSnapshot(chat_id=CHAT, message_id=2, kind="poll", payload=json.dumps({"closed": True})))
        await session.commit()
    try:
        yield db
    finally:
        await manager.close()


class TestEditedOnlyAndCount:
    async def test_edited_only_keeps_marked_and_kept_edits_and_drops_hidden_ones(self, adapter):
        rows = await adapter.get_messages_paginated(CHAT, limit=50, edited_only=True)
        assert sorted(row["id"] for row in rows) == [2, 4, 5]

    async def test_edited_only_combines_with_search(self, adapter):
        rows = await adapter.get_messages_paginated(CHAT, limit=50, edited_only=True, search="e")
        assert [row["id"] for row in rows] == [5]

    async def test_the_chat_count_uses_the_same_rule(self, adapter):
        stats = await adapter.get_chat_stats(CHAT)
        assert stats["edited_messages"] == 3
        assert (await adapter.get_chat_stats(OTHER_CHAT))["edited_messages"] == 1

    async def test_every_row_carries_its_version_count_and_snapshots(self, adapter):
        rows = {row["id"]: row for row in await adapter.get_messages_paginated(CHAT, limit=50)}
        assert rows[5]["version_count"] == 2 and rows[1]["version_count"] == 0
        assert rows[3]["edit_hide"] == 1
        assert rows[2]["snapshots"]["poll"]["payload"] == {"closed": True}

    async def test_a_jump_keeps_the_pencil_and_the_newest_poll(self, adapter):
        around = await adapter.get_messages_around(CHAT, 4, count=50)
        rows = {row["id"]: row for row in around["messages"]}
        assert rows[4]["version_count"] == 1 and rows[5]["version_count"] == 2
        assert rows[2]["snapshots"]["poll"]["payload"] == {"closed": True}


def _viewer(chat_ids=None, no_download=False) -> UserContext:
    return UserContext(username="v", role="viewer", allowed_chat_ids=chat_ids, no_download=no_download)


def _patched(db):
    return patch.object(deps, "db", db), patch.object(deps, "config", SimpleNamespace(display_chat_ids=None))


class TestMessagesRoute:
    async def test_edited_only_reaches_the_adapter_and_rows_get_removed_reactions(self):
        db = AsyncMock()
        db.get_messages_paginated = AsyncMock(return_value=[{"id": 7}, {"id": 8}])
        db.get_removed_reactions = AsyncMock(return_value={7: [{"emoji": "👍", "count": 2, "count_before": 5}]})
        p1, p2 = _patched(db)
        with p1, p2:
            rows = await get_messages(chat_id=1, user=_viewer({1}), edited_only=True)
        assert db.get_messages_paginated.call_args.kwargs["edited_only"] is True
        db.get_removed_reactions.assert_awaited_once_with(1, [7, 8])
        assert rows[0]["removed_reactions"][0]["count_before"] == 5
        assert rows[1]["removed_reactions"] == []

    async def test_edited_only_keeps_the_chat_access_check(self):
        db = AsyncMock()
        p1, p2 = _patched(db)
        with p1, p2, pytest.raises(HTTPException) as err:
            await get_messages(chat_id=2, user=_viewer({1}), edited_only=True)
        assert err.value.status_code == 403
        db.get_messages_paginated.assert_not_called()

    async def test_the_context_jump_carries_removed_reactions(self):
        db = AsyncMock()
        db.get_messages_around = AsyncMock(return_value={"messages": [{"id": 3}], "target_msg_id": 3})
        db.get_removed_reactions = AsyncMock(return_value={3: [{"emoji": "🔥", "count": 1}]})
        p1, p2 = _patched(db)
        with p1, p2:
            result = await get_message_context(chat_id=1, msg_id=3, user=_viewer({1}))
        assert result["messages"][0]["removed_reactions"] == [{"emoji": "🔥", "count": 1}]


class TestVersionsRoute:
    async def test_media_gets_a_url_and_never_its_path_or_row_id(self):
        db = AsyncMock()
        db.get_message_versions = AsyncMock(
            return_value=[
                {
                    "text": "old",
                    "entities": [{"type": "bold", "offset": 0, "length": 3}],
                    "media": [
                        {
                            "id": "c_5_photo",
                            "number": 1,
                            "type": "photo",
                            "file_path": "/m/1/a.jpg",
                            "downloaded": True,
                        },
                        {"id": "c_5_doc", "number": 2, "type": "document", "file_path": None, "downloaded": False},
                    ],
                }
            ]
        )
        p1, p2 = _patched(db)
        with p1, p2:
            versions = await get_message_versions(chat_id=1, message_id=5, user=_viewer({1}), limit=100)
        first, second = versions[0]["media"]
        assert first["url"] == "/api/chats/1/messages/5/media-versions/1"
        assert second["url"] is None
        for media in (first, second):
            assert "file_path" not in media and "id" not in media and "number" not in media
        assert versions[0]["entities"][0]["type"] == "bold"

    async def test_a_chat_the_viewer_may_not_see_is_refused(self):
        db = AsyncMock()
        p1, p2 = _patched(db)
        with p1, p2, pytest.raises(HTTPException) as err:
            await get_message_versions(chat_id=2, message_id=5, user=_viewer({1}), limit=100)
        assert err.value.status_code == 403
        db.get_message_versions.assert_not_called()


class TestServeMediaVersion:
    @pytest.fixture
    def media_root(self, tmp_path):
        root = tmp_path / "media"
        (root / "1").mkdir(parents=True)
        (root / "1" / "old.jpg").write_bytes(b"\xff\xd8old")
        (tmp_path / "outside.jpg").write_bytes(b"secret")
        return root.resolve()

    def _db(self, row):
        db = AsyncMock()
        db.get_media_version = AsyncMock(return_value=row)
        return db

    async def _serve(self, db, media_root, user, **kwargs):
        p1, p2 = _patched(db)
        with p1, p2, patch.object(deps, "_media_root", media_root):
            return await serve_media_version(chat_id=1, message_id=5, number=1, user=user, **{"download": 0, **kwargs})

    async def test_serves_the_earlier_file(self, media_root):
        db = self._db({"file_path": "1/old.jpg", "downloaded": 1, "file_name": "old.jpg"})
        response = await self._serve(db, media_root, _viewer({1}))
        assert str(response.path).endswith("1/old.jpg")
        db.get_media_version.assert_awaited_once_with(1, 5, 1)

    async def test_a_restricted_viewer_gets_403_on_another_chat(self, media_root):
        db = self._db({"file_path": "1/old.jpg", "downloaded": 1})
        p1, p2 = _patched(db)
        with p1, p2, patch.object(deps, "_media_root", media_root), pytest.raises(HTTPException) as err:
            await serve_media_version(chat_id=1, message_id=5, number=1, download=0, user=_viewer({2}))
        assert err.value.status_code == 403
        db.get_media_version.assert_not_called()

    async def test_a_no_download_login_may_view_but_not_download(self, media_root):
        db = self._db({"file_path": "1/old.jpg", "downloaded": 1})
        assert await self._serve(db, media_root, _viewer({1}, no_download=True))
        with pytest.raises(HTTPException) as err:
            await self._serve(db, media_root, _viewer({1}, no_download=True), download=1)
        assert err.value.status_code == 403

    @pytest.mark.parametrize(
        "row",
        [
            None,
            {"file_path": "1/old.jpg", "downloaded": 0},
            {"file_path": None, "downloaded": 1},
            {"file_path": "1/missing.jpg", "downloaded": 1},
            {"file_path": "1/../../outside.jpg", "downloaded": 1},
        ],
    )
    async def test_anything_else_is_the_uniform_404(self, media_root, row):
        with pytest.raises(HTTPException) as err:
            await self._serve(self._db(row), media_root, _viewer())
        assert err.value.status_code == 404

    async def test_a_download_is_an_attachment_named_after_the_file(self, media_root):
        db = self._db({"file_path": "1/old.jpg", "downloaded": 1, "file_name": "holiday.jpg"})
        response = await self._serve(db, media_root, _viewer(), download=1)
        assert "attachment" in response.headers["content-disposition"]
        assert "holiday.jpg" in response.headers["content-disposition"]
