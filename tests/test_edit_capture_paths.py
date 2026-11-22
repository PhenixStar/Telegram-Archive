"""The capture paths of the edit-history port: listener, sync pass, backfill-details, extraction, CLI."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telethon import events
from telethon.errors import ChannelPrivateError, FloodWaitError

from src.__main__ import create_parser
from src.telegram_backup import TelegramBackup
from tests.test_listener_extended import _make_listener_with_handlers

CHAT = -1001234567890
EDITED = datetime(2026, 11, 1, 12, 0)


def _message(**attrs):
    msg = MagicMock()
    msg.reply_to = None
    msg.id = 42
    msg.sender_id = 111
    msg.sender = None
    msg.date = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
    msg.text = "Hello"
    msg.raw_text = "Hello"
    msg.message = "Hello"
    msg.entities = None
    msg.reply_to_msg_id = None
    msg.edit_date = None
    msg.edit_hide = False
    msg.out = False
    msg.grouped_id = None
    msg.media = None
    for key, value in attrs.items():
        setattr(msg, key, value)
    return msg


def _event(message):
    event = MagicMock()
    event.chat_id = CHAT
    event.message = message
    event.get_chat = AsyncMock(return_value=MagicMock(title="Group"))
    event.get_sender = AsyncMock(return_value=None)
    return event


# ---------------------------------------------------------------------------
# Listener
# ---------------------------------------------------------------------------


class TestListenerEdits:
    async def test_an_edit_of_a_message_not_archived_is_stored_quietly(self):
        listener, handlers, db, _ = _make_listener_with_handlers()
        db.update_message_text = AsyncMock(return_value="not_found")
        listener._notifier = MagicMock(notify=AsyncMock())

        await handlers[events.MessageEdited](_event(_message(edit_date=EDITED)))

        db.insert_message.assert_awaited_once()
        stored = db.insert_message.await_args.args[0]
        assert stored["edit_date"] == EDITED
        assert stored["version_source"] == "listener"
        assert listener.stats["edits_stored_as_new"] == 1
        assert listener.stats["new_messages_saved"] == 0
        assert listener.stats["new_messages_received"] == 0
        listener._notifier.notify.assert_not_awaited()

    async def test_a_not_found_edit_counts_as_skipped_when_nothing_is_stored(self):
        listener, handlers, db, _ = _make_listener_with_handlers(listen_new_messages=False)
        db.update_message_text = AsyncMock(return_value="not_found")

        await handlers[events.MessageEdited](_event(_message(edit_date=EDITED)))

        db.insert_message.assert_not_awaited()
        assert listener.stats["edits_skipped"] == 1

    async def test_a_replaced_photo_is_kept_and_the_new_one_fetched(self):
        from telethon.tl.types import MessageMediaPhoto, Photo

        listener, handlers, db, _ = _make_listener_with_handlers()
        db.keep_replaced_media = AsyncMock(return_value=True)
        db.insert_media = AsyncMock(return_value=f"{CHAT}_42_photo")
        listener._download_media = AsyncMock(return_value=("/media/x.jpg", "x.jpg", None))
        notify = AsyncMock()
        listener._notify_update = notify
        photo = Photo(id=5987654321098765432, access_hash=0, file_reference=b"", date=None, sizes=[], dc_id=1)
        message = _message(edit_date=EDITED, media=MessageMediaPhoto(photo=photo))

        await handlers[events.MessageEdited](_event(message))

        assert db.keep_replaced_media.await_args.args[3] == "5987654321098765432"
        assert db.update_message_text.await_args.kwargs["media_changed"] is True
        written = db.insert_media.await_args.args[0]
        assert (written["telegram_file_id"], written["version_source"]) == ("5987654321098765432", "listener")
        frame = notify.await_args.args[1]
        assert frame["media"]["id"] == f"{CHAT}_42_photo"
        assert frame["edit_hide"] == 0

    async def test_new_messages_store_an_empty_formatting_list(self):
        listener, handlers, db, _ = _make_listener_with_handlers()

        await handlers[events.NewMessage](_event(_message()))

        raw = db.insert_message.await_args.args[0]["raw_data"]
        assert raw["entities"] == []

    async def test_a_poll_update_snapshots_every_archived_message_holding_the_poll(self):
        from telethon.tl.types import PollResults, UpdateMessagePoll

        listener, handlers, db, _ = _make_listener_with_handlers()
        db.find_poll_messages = AsyncMock(return_value=[(CHAT, 7, None), (CHAT, 8, None)])
        db.record_message_snapshots = AsyncMock(return_value=["poll"])
        handler = next(fn for key, fn in handlers.items() if UpdateMessagePoll in (getattr(key, "types", None) or ()))

        update = UpdateMessagePoll(poll_id=77, results=PollResults(results=[], total_voters=3))
        await handler(update)
        await handler(update)  # the lookup is cached

        assert db.find_poll_messages.await_count == 1
        assert [call.args[1] for call in db.record_message_snapshots.await_args_list] == [7, 8, 7, 8]
        assert listener.stats["snapshots_kept"] == 4


# ---------------------------------------------------------------------------
# Sync pass
# ---------------------------------------------------------------------------


def _sync_backup(local, remote, unflagged=()):
    db = MagicMock()
    db.get_messages_sync_data = AsyncMock(return_value=local)
    db.get_unflagged_edit_ids = AsyncMock(return_value=set(unflagged))
    db.fill_edit_hide = AsyncMock(return_value=True)
    db.update_message_text = AsyncMock(return_value="applied")
    db.keep_replaced_media = AsyncMock(return_value=False)
    db.record_message_snapshots = AsyncMock(return_value=[])
    backup = TelegramBackup.__new__(TelegramBackup)
    backup.client = MagicMock(get_messages=AsyncMock(return_value=remote))
    backup._connection = None
    backup.config = SimpleNamespace(deletion_mode="soft", sync_deletions_edits_days=0)
    backup.db = db
    return backup, db


class TestSyncPass:
    async def test_same_edit_of_an_unflagged_row_fills_only_the_flag(self):
        remote = [SimpleNamespace(id=1, edit_date=EDITED, edit_hide=True, media=None, message="x")]
        backup, db = _sync_backup({1: EDITED}, remote, unflagged={1})

        await backup._sync_deletions_and_edits(CHAT, "entity")

        db.fill_edit_hide.assert_awaited_once_with(CHAT, 1, EDITED, 1)
        db.update_message_text.assert_not_awaited()

    async def test_a_replaced_file_is_downloaded_after_the_edit(self):
        remote = [SimpleNamespace(id=1, edit_date=EDITED, edit_hide=False, media=MagicMock(), message="x")]
        backup, db = _sync_backup({1: None}, remote)
        backup._keep_replaced_media = AsyncMock(return_value=True)
        backup._download_replaced_media = AsyncMock()

        await backup._sync_deletions_and_edits(CHAT, "entity")

        assert db.update_message_text.await_args.kwargs["media_changed"] is True
        assert db.update_message_text.await_args.kwargs["source"] == "sync"
        backup._download_replaced_media.assert_awaited_once()

    async def test_a_preview_in_hand_is_compared_on_every_pass(self):
        from telethon.tl.types import MessageMediaWebPage, WebPage

        page = WebPage(id=1, url="https://e.com", display_url="e.com", hash=0, title="T")
        remote = [SimpleNamespace(id=1, edit_date=None, media=MessageMediaWebPage(webpage=page), message="x")]
        backup, db = _sync_backup({1: None}, remote)

        await backup._sync_deletions_and_edits(CHAT, "entity")

        db.record_message_snapshots.assert_awaited_once()
        assert db.record_message_snapshots.await_args.args[2] == {"preview": {"url": "https://e.com", "title": "T"}}


# ---------------------------------------------------------------------------
# backfill-details
# ---------------------------------------------------------------------------


def _backfill_backup(rows_by_chat, remote_by_chat):
    db = MagicMock()
    db.get_chats_with_messages = AsyncMock(return_value=list(rows_by_chat))
    db.get_edit_hide_backfill_rows = AsyncMock(side_effect=lambda chat: rows_by_chat.get(chat, []))
    db.fill_edit_hide = AsyncMock(return_value=True)
    backup = TelegramBackup.__new__(TelegramBackup)

    async def get_entity(chat):
        if isinstance(remote_by_chat.get(chat), Exception):
            raise remote_by_chat[chat]
        return chat

    async def get_messages(entity, ids):
        return [m for m in remote_by_chat[entity] if m.id in ids]

    backup.client = MagicMock(get_entity=get_entity, get_messages=AsyncMock(side_effect=get_messages))
    backup.db = db
    return backup, db


class TestBackfillDetails:
    @pytest.fixture(autouse=True)
    def _no_pause(self, monkeypatch):
        monkeypatch.setattr("src.telegram_backup.DETAILS_BACKFILL_PAUSE_SECONDS", 0)

    async def test_dry_run_counts_and_writes_nothing(self):
        rows = {CHAT: [(1, EDITED), (2, EDITED), (3, EDITED)]}
        remote = {
            CHAT: [
                SimpleNamespace(id=1, edit_date=EDITED.replace(tzinfo=UTC), edit_hide=True),
                SimpleNamespace(id=2, edit_date=datetime(2026, 11, 2), edit_hide=False),
            ]
        }
        backup, db = _backfill_backup(rows, remote)

        summary = await backup.backfill_details()

        assert summary["edits"] == {"hidden": 1, "shown": 0, "date_changed": 1, "already_filled": 0, "not_served": 1}
        db.fill_edit_hide.assert_not_awaited()

    async def test_apply_fills_through_the_guarded_write(self):
        rows = {CHAT: [(1, EDITED)]}
        remote = {CHAT: [SimpleNamespace(id=1, edit_date=EDITED, edit_hide=False)]}
        backup, db = _backfill_backup(rows, remote)
        db.fill_edit_hide = AsyncMock(return_value=False)  # filled meanwhile

        summary = await backup.backfill_details(chat_id=CHAT, apply=True)

        db.fill_edit_hide.assert_awaited_once_with(CHAT, 1, EDITED, 0)
        assert summary["edits"]["already_filled"] == 1

    async def test_a_chat_no_longer_served_is_counted_and_skipped(self):
        backup, _ = _backfill_backup({CHAT: [(1, EDITED)]}, {CHAT: ChannelPrivateError(request=None)})

        summary = await backup.backfill_details()

        assert (summary["chats_unavailable"], summary["edits"]["not_served"]) == (1, 1)

    async def test_a_flood_wait_stops_the_run(self):
        backup, _ = _backfill_backup({CHAT: [(1, EDITED)], CHAT - 1: [(2, EDITED)]}, {})
        error = FloodWaitError(request=None, capture=0)
        error.seconds = 4000
        backup.client.get_entity = AsyncMock(side_effect=error)

        summary = await backup.backfill_details()

        assert summary["flood_wait_seconds"] == 4000
        assert backup.client.get_entity.await_count == 1


def test_backfill_details_is_an_explicit_dry_run_by_default():
    args = create_parser().parse_args(["backfill-details"])
    assert (args.command, args.apply, args.chat_id) == ("backfill-details", False, None)
    args = create_parser().parse_args(["backfill-details", "--apply", "-c", "-100"])
    assert (args.apply, args.chat_id) == (True, -100)


# ---------------------------------------------------------------------------
# Backup extraction
# ---------------------------------------------------------------------------


async def test_a_backup_read_that_replaced_the_media_moves_the_edit():
    from telethon.tl.types import MessageMediaPhoto, Photo

    backup = TelegramBackup.__new__(TelegramBackup)
    backup.client = MagicMock()
    backup.db = MagicMock(upsert_user=AsyncMock(), reconcile_replaced_media=AsyncMock(return_value="replaced"))
    backup.config = MagicMock()
    backup.config.should_download_media_for_chat = MagicMock(return_value=True)
    backup._process_media = AsyncMock(return_value={"id": f"{CHAT}_42_photo", "type": "photo", "downloaded": True})
    backup._resolve_forward_source_name = AsyncMock(return_value=None)
    photo = Photo(id=5987654321098765432, access_hash=0, file_reference=b"", date=None, sizes=[], dc_id=1)
    message = _message(edit_date=EDITED, media=MessageMediaPhoto(photo=photo), fwd_from=None, post_author=None)
    message.action = None
    message.reactions = None

    data = await backup._process_message(message, CHAT)

    assert data["media_replaced"] is True
    assert data["version_source"] == "backup"
    assert data["keeps_older_text"] is True
    assert data["_media_data"]["telegram_file_id"] == "5987654321098765432"
    assert backup.db.reconcile_replaced_media.await_args.kwargs["source"] == "backup"


async def test_a_backup_read_of_superseded_media_downloads_nothing():
    """The archive records another file and the read shows no replacing edit: no download, counted."""
    from telethon.tl.types import MessageMediaPhoto, Photo

    backup = TelegramBackup.__new__(TelegramBackup)
    backup.client = MagicMock()
    backup.db = MagicMock(upsert_user=AsyncMock(), reconcile_replaced_media=AsyncMock(return_value="superseded"))
    backup.config = MagicMock()
    backup.config.should_download_media_for_chat = MagicMock(return_value=True)
    backup._process_media = AsyncMock(return_value={"id": f"{CHAT}_42_photo", "type": "photo", "downloaded": True})
    backup._resolve_forward_source_name = AsyncMock(return_value=None)
    photo = Photo(id=5987654321098765432, access_hash=0, file_reference=b"", date=None, sizes=[], dc_id=1)
    message = _message(edit_date=EDITED, media=MessageMediaPhoto(photo=photo), fwd_from=None, post_author=None)
    message.action = None
    message.reactions = None

    data = await backup._process_message(message, CHAT)

    backup._process_media.assert_not_awaited()
    assert "_media_data" not in data and "media_replaced" not in data
    assert backup.superseded_media_skipped == 1
