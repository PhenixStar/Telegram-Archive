"""The listener resumes from the update state saved in the session file.

Built on a real TelegramClient over a temporary SQLiteSession that never
connects, so the Telethon internals the helper relies on are the real ones.
"""

import asyncio
import datetime
import inspect
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import telethon
from telethon import TelegramClient
from telethon._updates import SessionState
from telethon._updates.messagebox import ENTRY_ACCOUNT
from telethon._updates.messagebox import State as BoxState
from telethon.sessions import SQLiteSession
from telethon.tl import types
from telethon.tl.types.updates import (
    ChannelDifferenceEmpty,
    ChannelDifferenceTooLong,
    DifferenceEmpty,
    DifferenceTooLong,
    State,
)

from src import update_state
from src.listener import TelegramListener
from src.update_state import remember_saved_state, resume_saved_state

LOGGER = "src.update_state"
CHANNEL_ID = 123
CHANNEL_HASH = 4242
NO_HASH_ID = 456
SAVED_DATE = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)


def _state(pts: int) -> State:
    return State(pts=pts, qts=0, date=SAVED_DATE, seq=7, unread_count=0)


def _seed_session(path: str, *, account_pts: int | None = 500) -> None:
    session = SQLiteSession(path)
    if account_pts is not None:
        session.set_update_state(0, _state(account_pts))
        session.set_update_state(CHANNEL_ID, _state(40))
        session.process_entities([types.InputPeerChannel(CHANNEL_ID, CHANNEL_HASH)])
    session.save()
    session.close()


def _client(path: str) -> TelegramClient:
    return TelegramClient(path, 12345, "0123456789abcdef0123456789abcdef")


def _simulate_on_login(client: TelegramClient, pts: int = 900) -> None:
    """What Telethon's _on_login does without catch_up=True: the box jumps to now."""
    now = int(datetime.datetime.now(datetime.UTC).timestamp())
    client._message_box.load(SessionState(0, 0, False, pts, 0, now, 0, None), [])


@pytest.fixture(autouse=True)
def _no_deferred_rows_between_tests():
    update_state._deferred.clear()
    yield
    update_state._deferred.clear()


@pytest.fixture
def session_path(tmp_path):
    return str(tmp_path / "account")


class TestRoundTrip:
    async def test_saved_state_is_loaded_after_login_reset(self, session_path, caplog):
        _seed_session(session_path)
        client = _client(session_path)
        await remember_saved_state(client)
        _simulate_on_login(client)

        with caplog.at_level(logging.INFO, logger=LOGGER):
            await resume_saved_state(client)

        box = client._message_box
        assert box.map[ENTRY_ACCOUNT].pts == 500
        assert box.map[CHANNEL_ID].pts == 40
        assert client._mb_entity_cache.get(CHANNEL_ID).hash == CHANNEL_HASH
        lines = [r.getMessage() for r in caplog.records]
        assert len(lines) == 1
        assert "account gap 400 pts" in lines[0]
        assert "1 channels (0 without access hash)" in lines[0]
        client.session.close()

    async def test_restored_channels_begin_their_difference_at_once(self, session_path):
        """Without this, Telethon waits 15 minutes and a busy channel's gap goes TooLong."""
        _seed_session(session_path)
        session = SQLiteSession(session_path)
        session.set_update_state(NO_HASH_ID, _state(60))
        session.save()
        session.close()
        client = _client(session_path)
        await remember_saved_state(client)
        _simulate_on_login(client)

        await resume_saved_state(client)

        box = client._message_box
        assert CHANNEL_ID in box.getting_diff_for
        assert ENTRY_ACCOUNT in box.getting_diff_for  # so the account difference still goes first
        assert NO_HASH_ID not in box.getting_diff_for
        assert box.map[NO_HASH_ID].pts == 60  # kept, not dropped by a hashless difference
        req = box.get_channel_difference(client._mb_entity_cache)
        assert req.channel.channel_id == CHANNEL_ID
        assert req.pts == 40
        client.session.close()

    async def test_without_try_begin_get_diff_the_load_still_works(self, session_path, monkeypatch, caplog):
        from telethon._updates.messagebox import MessageBox

        monkeypatch.delattr(MessageBox, "try_begin_get_diff")
        _seed_session(session_path)
        client = _client(session_path)
        await remember_saved_state(client)
        _simulate_on_login(client)

        with caplog.at_level(logging.INFO, logger=LOGGER):
            await resume_saved_state(client)

        assert client._message_box.map[CHANNEL_ID].pts == 40
        assert not client._message_box.getting_diff_for
        assert [r.levelno for r in caplog.records] == [logging.INFO]
        client.session.close()

    async def test_premise_without_resume_the_box_stays_at_now(self, session_path):
        """Premise: Telethon alone ignores the saved rows."""
        _seed_session(session_path)
        client = _client(session_path)
        await remember_saved_state(client)
        _simulate_on_login(client)

        assert client._message_box.map[ENTRY_ACCOUNT].pts == 900
        assert CHANNEL_ID not in client._message_box.map
        client.session.close()

    async def test_resume_is_used_once_per_client(self, session_path):
        _seed_session(session_path)
        client = _client(session_path)
        await remember_saved_state(client)
        _simulate_on_login(client)
        await resume_saved_state(client)

        client._message_box.map[ENTRY_ACCOUNT].pts = 700
        await resume_saved_state(client)  # a watchdog restart on the same shared client

        assert client._message_box.map[ENTRY_ACCOUNT].pts == 700
        client.session.close()

    async def test_state_is_read_before_connect_overwrites_it(self, session_path):
        """The stash survives the keepalive rewriting update_state after connect()."""
        _seed_session(session_path)
        client = _client(session_path)
        await remember_saved_state(client)
        client.session.set_update_state(0, _state(900))
        _simulate_on_login(client)

        await resume_saved_state(client)

        assert client._message_box.map[ENTRY_ACCOUNT].pts == 500
        client.session.close()

    async def test_never_remembered_client_reads_the_session_once_at_resume(self, session_path):
        """A shared client built elsewhere: read at its first resume, never again."""
        _seed_session(session_path)
        client = _client(session_path)
        _simulate_on_login(client)

        await resume_saved_state(client)
        assert client._message_box.map[ENTRY_ACCOUNT].pts == 500

        client._message_box.map[ENTRY_ACCOUNT].pts = 700
        await resume_saved_state(client)
        assert client._message_box.map[ENTRY_ACCOUNT].pts == 700
        client.session.close()


class TestNothingToLoad:
    @pytest.mark.parametrize("account_pts", [None, 0])
    async def test_fresh_session_leaves_the_box_alone(self, session_path, account_pts, caplog):
        _seed_session(session_path, account_pts=account_pts)
        client = _client(session_path)
        await remember_saved_state(client)
        _simulate_on_login(client)

        with caplog.at_level(logging.INFO, logger=LOGGER):
            await resume_saved_state(client)

        assert client._message_box.map[ENTRY_ACCOUNT].pts == 900
        assert [r.getMessage() for r in caplog.records] == ["No saved update state, nothing to replay"]
        client.session.close()

    async def test_difference_in_flight_is_waited_for_then_loaded(self, session_path, monkeypatch):
        monkeypatch.setattr(update_state, "_DIFF_WAIT_SECONDS", 0.01)
        _seed_session(session_path)
        client = _client(session_path)
        await remember_saved_state(client)
        _simulate_on_login(client)
        box = client._message_box
        box.getting_diff_for = {ENTRY_ACCOUNT}

        async def finish_the_difference():
            await asyncio.sleep(0.03)
            box.map[ENTRY_ACCOUNT].pts = 950  # what the in-flight difference fetched
            box.getting_diff_for = set()

        finisher = asyncio.create_task(finish_the_difference())
        await resume_saved_state(client)
        await finisher

        assert box.map[ENTRY_ACCOUNT].pts == 500
        client.session.close()

    def _busy_client(self, session_path, monkeypatch, *, connected=True):
        monkeypatch.setattr(update_state, "_DIFF_WAIT_SECONDS", 0)
        monkeypatch.setattr(update_state, "_RETRY_WAIT_SECONDS", 0.01)
        _seed_session(session_path)
        client = _client(session_path)
        client.is_connected = lambda: connected
        client.catch_up = AsyncMock()
        return client

    async def _settle(self):
        while update_state._retries:
            await asyncio.gather(*update_state._retries)

    async def test_difference_still_in_flight_is_retried_once_it_finishes(self, session_path, monkeypatch, caplog):
        client = self._busy_client(session_path, monkeypatch)
        await remember_saved_state(client)
        _simulate_on_login(client)
        box = client._message_box
        box.getting_diff_for = {ENTRY_ACCOUNT}

        with caplog.at_level(logging.INFO, logger=LOGGER):
            await resume_saved_state(client)
            assert box.map[ENTRY_ACCOUNT].pts == 900  # deferred, not loaded yet
            client.catch_up.assert_not_awaited()

            await asyncio.sleep(0.03)
            box.map[ENTRY_ACCOUNT].pts = 950
            box.getting_diff_for = set()
            await self._settle()

        assert box.map[ENTRY_ACCOUNT].pts == 500
        client.catch_up.assert_awaited_once()
        lines = [(r.levelno, r.getMessage()) for r in caplog.records]
        assert lines[0] == (logging.INFO, "Update difference still running; restart replay deferred until it finishes")
        assert len(lines) == 2 and "account gap 450 pts" in lines[1][1]
        client.session.close()

    async def test_retry_gives_up_with_one_warning(self, session_path, monkeypatch, caplog):
        client = self._busy_client(session_path, monkeypatch)
        monkeypatch.setattr(update_state, "_RETRY_WAIT_STEPS", 3)
        await remember_saved_state(client)
        _simulate_on_login(client)
        client._message_box.getting_diff_for = {ENTRY_ACCOUNT}

        with caplog.at_level(logging.INFO, logger=LOGGER):
            await resume_saved_state(client)
            await self._settle()

        assert client._message_box.map[ENTRY_ACCOUNT].pts == 900
        client.catch_up.assert_not_awaited()
        assert caplog.records[-1].levelno == logging.WARNING
        assert "still running after 10 minutes" in caplog.records[-1].getMessage()
        client.session.close()

    async def test_disconnect_during_retry_keeps_the_stash_for_the_next_connect(self, session_path, monkeypatch):
        client = self._busy_client(session_path, monkeypatch, connected=False)
        await remember_saved_state(client)
        _simulate_on_login(client)
        client._message_box.getting_diff_for = {ENTRY_ACCOUNT}

        await resume_saved_state(client)
        await self._settle()
        client.catch_up.assert_not_awaited()
        assert client._message_box.map[ENTRY_ACCOUNT].pts == 900

        # The next listener.connect() on this client retries with the same rows.
        client._message_box.getting_diff_for = set()
        await resume_saved_state(client)
        assert client._message_box.map[ENTRY_ACCOUNT].pts == 500
        assert update_state._deferred == {}
        client.session.close()

    async def test_disconnect_during_retry_hands_the_rows_to_a_new_client(self, session_path, monkeypatch):
        """An owned listener builds a new client; the old one's disconnect saved its newer state."""
        client = self._busy_client(session_path, monkeypatch, connected=False)
        await remember_saved_state(client)
        _simulate_on_login(client)
        client._message_box.getting_diff_for = {ENTRY_ACCOUNT}
        await resume_saved_state(client)
        await self._settle()
        client.session.set_update_state(0, _state(900))  # what disconnect() persists
        client.session.save()
        client.session.close()

        failed = _client(session_path)  # connect() or the authorization check raised
        await remember_saved_state(failed)
        failed.session.close()

        replacement = _client(session_path)
        await remember_saved_state(replacement)
        _simulate_on_login(replacement)
        await resume_saved_state(replacement)

        assert replacement._message_box.map[ENTRY_ACCOUNT].pts == 500
        assert update_state._deferred == {}
        replacement.session.close()

    async def test_retry_failure_warns_with_the_type_name_only(self, session_path, monkeypatch, caplog):
        client = self._busy_client(session_path, monkeypatch)
        await remember_saved_state(client)
        _simulate_on_login(client)
        client._message_box.getting_diff_for = {ENTRY_ACCOUNT}
        client.catch_up = AsyncMock(side_effect=RuntimeError("secret detail"))

        with caplog.at_level(logging.INFO, logger=LOGGER):
            await resume_saved_state(client)
            client._message_box.getting_diff_for = set()
            await self._settle()

        assert caplog.records[-1].getMessage() == "Could not load saved update state (RuntimeError); live updates only"
        client.session.close()


class TestFallback:
    async def test_read_failure_warns_with_the_type_name_only(self, caplog):
        client = MagicMock()
        client.session.get_update_states.side_effect = OSError("disk /secret/path")

        with caplog.at_level(logging.WARNING, logger=LOGGER):
            await remember_saved_state(client)

        assert [r.getMessage() for r in caplog.records] == [
            "Could not read saved update state (OSError); live updates only"
        ]


class TestTooLongWarning:
    def _client_with_channel(self, session_path):
        client = _client(session_path)
        _simulate_on_login(client)
        client._message_box.map[CHANNEL_ID] = BoxState(pts=40, deadline=0)
        update_state._watch_too_long(client._message_box)
        return client

    def _request(self):
        return MagicMock(channel=types.InputChannel(CHANNEL_ID, CHANNEL_HASH))

    def test_channel_too_long_logs_one_warning_without_the_channel_id(self, session_path, caplog):
        client = self._client_with_channel(session_path)
        diff = ChannelDifferenceTooLong(
            dialog=MagicMock(pts=400), messages=[], chats=[], users=[], final=True, timeout=None
        )

        with caplog.at_level(logging.WARNING, logger=LOGGER):
            client._message_box.apply_channel_difference(self._request(), diff, client._mb_entity_cache)

        lines = [r.getMessage() for r in caplog.records]
        assert lines == [f"Telegram dropped a channel's replay as too long (pts 40→400); {update_state._TOO_LONG_TAIL}"]
        assert str(CHANNEL_ID) not in lines[0]
        assert client._message_box.map[CHANNEL_ID].pts == 400
        client.session.close()

    def test_control_an_ordinary_difference_logs_nothing(self, session_path, caplog):
        client = self._client_with_channel(session_path)
        client._message_box.getting_diff_for.add(CHANNEL_ID)
        diff = ChannelDifferenceEmpty(pts=41, final=True)

        with caplog.at_level(logging.WARNING, logger=LOGGER):
            client._message_box.apply_channel_difference(self._request(), diff, client._mb_entity_cache)

        assert caplog.records == []
        client.session.close()

    def _client_with_account_diff(self, session_path):
        client = _client(session_path)
        _simulate_on_login(client, pts=500)
        update_state._watch_too_long(client._message_box)
        client._message_box.getting_diff_for = {ENTRY_ACCOUNT}
        return client

    def test_account_too_long_logs_one_warning(self, session_path, caplog):
        client = self._client_with_account_diff(session_path)

        with caplog.at_level(logging.WARNING, logger=LOGGER):
            client._message_box.apply_difference(DifferenceTooLong(pts=900), client._mb_entity_cache)

        lines = [r.getMessage() for r in caplog.records]
        assert lines == [
            f"Telegram dropped the account replay as too long (pts 500→900); {update_state._TOO_LONG_TAIL}"
        ]
        assert client._message_box.map[ENTRY_ACCOUNT].pts == 900
        client.session.close()

    def test_control_an_ordinary_account_difference_logs_nothing(self, session_path, caplog):
        client = self._client_with_account_diff(session_path)

        with caplog.at_level(logging.WARNING, logger=LOGGER):
            client._message_box.apply_difference(DifferenceEmpty(date=SAVED_DATE, seq=8), client._mb_entity_cache)

        assert caplog.records == []
        client.session.close()

    def test_wraps_only_once(self, session_path):
        client = self._client_with_channel(session_path)
        update_state._watch_too_long(client._message_box)
        assert type(client._message_box) is update_state._WatchedMessageBox
        client.session.close()


class TestTelethonContract:
    """Fails loudly if Telethon changes the private API this module relies on."""

    def test_private_api_is_still_there(self, session_path):
        import telethon._updates as updates

        client = _client(session_path)
        box = client._message_box
        assert callable(box.load)
        assert isinstance(box.getting_diff_for, set)
        assert callable(client._mb_entity_cache.put)
        assert list(inspect.signature(box.try_begin_get_diff).parameters) == ["entry", "reason"]
        assert list(inspect.signature(box.apply_channel_difference).parameters) == ["request", "diff", "chat_hashes"]
        assert list(inspect.signature(box.apply_difference).parameters) == ["diff", "chat_hashes"]
        for name in ("SessionState", "ChannelState", "Entity", "EntityType"):
            assert hasattr(updates, name)
        client.session.close()

    def test_telethon_version_is_the_one_this_was_checked_against(self):
        # 1.46.0 was diffed against 1.45.0 file by file: outside telethon/tl
        # (a layer bump) only client/messages.py and version.py changed, so
        # connect(), _on_login, catch_up and the MessageBox code are identical.
        assert telethon.__version__ == "1.46.0", (
            "Telethon changed: re-read src/update_state.py against the new connect(), "
            "_on_login and MessageBox.load before bumping this pin"
        )


class TestTelethonInternalsMissing:
    async def test_replay_is_disabled_with_one_warning(self, session_path, monkeypatch, caplog):
        monkeypatch.setattr(update_state, "MessageBox", None)
        monkeypatch.setattr(update_state, "_unavailable_warned", False)
        _seed_session(session_path)
        client = _client(session_path)

        with caplog.at_level(logging.INFO, logger=LOGGER):
            await remember_saved_state(client)
            await remember_saved_state(client)
            _simulate_on_login(client)
            await resume_saved_state(client)

        assert client._message_box.map[ENTRY_ACCOUNT].pts == 900
        assert [r.getMessage() for r in caplog.records] == [
            "Telethon internals changed; restart replay disabled, live updates only"
        ]
        client.session.close()


# ---------------------------------------------------------------------------
# Wiring: listener.connect() and TelegramConnection
# ---------------------------------------------------------------------------


class _RecordingClient:
    """A shared client that records handler registration and catch-up in order."""

    def __init__(self, calls: list):
        self.calls = calls

    def is_connected(self):
        return True

    async def get_me(self):
        return MagicMock()

    def on(self, event):
        def register(callback):
            self.calls.append("handler")
            return callback

        return register

    async def catch_up(self):
        self.calls.append("catch_up")


def _listener_config():
    config = MagicMock()
    config.mass_operation_threshold = 10
    config.mass_operation_window_seconds = 30
    config.skip_topic_ids = {}
    return config


def _listener_db():
    db = AsyncMock()
    db.get_all_chats = AsyncMock(return_value=[])
    db.get_metadata = AsyncMock(return_value=None)
    return db


async def _connect(listener):
    with patch("src.db.get_db_manager", new_callable=AsyncMock, return_value=MagicMock(_is_sqlite=True)):
        await listener.connect()


class TestListenerConnect:
    async def test_resume_and_catch_up_run_after_every_handler(self, monkeypatch):
        calls: list = []
        client = _RecordingClient(calls)

        async def fake_resume(c):
            calls.append("resume")

        monkeypatch.setattr("src.listener.resume_saved_state", fake_resume)
        await _connect(TelegramListener(_listener_config(), _listener_db(), client=client))

        assert calls.count("handler") >= 5
        assert calls[-2:] == ["resume", "catch_up"]

    async def test_load_failure_warns_and_listener_still_catches_up(self, caplog):
        calls: list = []
        client = _RecordingClient(calls)
        client.session = MagicMock()
        client.session.get_update_states.return_value = [(0, _state(500))]
        client._message_box = MagicMock(getting_diff_for=set(), map={})
        client._message_box.load.side_effect = RuntimeError("boom")
        await remember_saved_state(client)

        with caplog.at_level(logging.WARNING, logger=LOGGER):
            await _connect(TelegramListener(_listener_config(), _listener_db(), client=client))

        assert calls[-1] == "catch_up"
        assert [r.getMessage() for r in caplog.records if r.name == LOGGER] == [
            "Could not load saved update state (RuntimeError); live updates only"
        ]

    async def test_owned_client_is_remembered_before_connect(self, monkeypatch):
        calls: list = []
        client = MagicMock()
        client.connect = AsyncMock(side_effect=lambda: calls.append("connect"))
        client.is_user_authorized = AsyncMock(return_value=True)
        client.get_me = AsyncMock()
        client.catch_up = AsyncMock()
        client.on = lambda event: lambda fn: fn

        async def fake_remember(c):
            calls.append("remember")

        monkeypatch.setattr("src.listener.remember_saved_state", fake_remember)
        monkeypatch.setattr("src.listener.resume_saved_state", AsyncMock())
        monkeypatch.setattr("src.listener.TelegramClient", MagicMock(return_value=client))
        config = _listener_config()
        config.get_telegram_client_kwargs.return_value = {}

        await _connect(TelegramListener(config, _listener_db()))

        assert calls[:2] == ["remember", "connect"]


class TestConnectionRemembers:
    def _connection(self, tmp_path, *, enable_listener):
        from src.connection import TelegramConnection

        config = MagicMock()
        config.session_path = str(tmp_path / "s")
        (tmp_path / "s.session").touch()
        config.api_id = 12345
        config.api_hash = "abcdef"
        config.enable_listener = enable_listener
        config.get_telegram_client_kwargs.return_value = {}
        return TelegramConnection(config)

    def _client(self, calls):
        client = AsyncMock()
        client.connect = AsyncMock(side_effect=lambda: calls.append("client.connect"))
        client.is_user_authorized = AsyncMock(return_value=True)
        client.get_me = AsyncMock(return_value=MagicMock())
        client.session = MagicMock()
        client.session._conn = None
        return client

    @pytest.mark.parametrize("enable_listener", [True, False])
    async def test_remembers_before_connect_only_with_the_listener(self, tmp_path, enable_listener):
        from src.connection import TelegramConnection

        calls: list[str] = []
        conn = self._connection(tmp_path, enable_listener=enable_listener)
        client = self._client(calls)
        with (
            patch("src.connection.TelegramClient", return_value=client),
            patch(
                "src.update_state.remember_saved_state",
                new_callable=AsyncMock,
                side_effect=lambda c: calls.append("remember"),
            ),
            patch.object(TelegramConnection, "_session_has_auth", return_value=False),
        ):
            await conn.connect()

        if enable_listener:
            assert calls[:2] == ["remember", "client.connect"]
        else:
            assert "remember" not in calls
