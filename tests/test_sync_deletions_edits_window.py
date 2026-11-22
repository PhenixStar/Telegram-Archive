"""SYNC_DELETIONS_EDITS_DAYS: the deletion/edit sync can re-check only recent messages.

Opt-in: the default 0 keeps the full-history sweep the fork always ran.
"""

import logging
import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.config import Config, sync_deletions_edits_window
from src.db.adapter import DatabaseAdapter
from src.db.base import DatabaseManager
from src.listener import TelegramListener
from src.message_utils import utcnow_naive
from src.telegram_backup import TelegramBackup


def _config_with(env: dict, tmp_path) -> Config:
    base = {"BACKUP_PATH": str(tmp_path), "DATABASE_DIR": str(tmp_path), "CHAT_TYPES": "private"}
    with patch.dict(os.environ, {**base, **env}, clear=True):
        return Config()


class TestConfig:
    def test_default_is_zero_full_sweep(self, tmp_path):
        config = _config_with({}, tmp_path)
        assert config.sync_deletions_edits_days == 0.0
        assert config.sync_deletions_edits is False

    def test_value_is_read(self, tmp_path):
        assert _config_with({"SYNC_DELETIONS_EDITS_DAYS": "14"}, tmp_path).sync_deletions_edits_days == 14.0
        assert _config_with({"SYNC_DELETIONS_EDITS_DAYS": "0.5"}, tmp_path).sync_deletions_edits_days == 0.5

    def test_negative_is_floored_and_empty_is_default(self, tmp_path):
        assert _config_with({"SYNC_DELETIONS_EDITS_DAYS": "-3"}, tmp_path).sync_deletions_edits_days == 0.0
        assert _config_with({"SYNC_DELETIONS_EDITS_DAYS": ""}, tmp_path).sync_deletions_edits_days == 0.0

    def test_non_number_stops_startup(self, tmp_path):
        with pytest.raises(ValueError):
            _config_with({"SYNC_DELETIONS_EDITS_DAYS": "two weeks"}, tmp_path)

    def test_summary_names_the_window(self, tmp_path, caplog):
        config = _config_with({"SYNC_DELETIONS_EDITS": "true", "SYNC_DELETIONS_EDITS_DAYS": "14"}, tmp_path)
        with caplog.at_level(logging.WARNING, logger="src.config"):
            config.log_summary()
        assert any("last 14 days" in r.getMessage() for r in caplog.records)


class TestWindowHelper:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [(0, 0.0), (7, 7.0), (1.5, 1.5), (-2, 0.0), (True, 0.0), ("7", 0.0), (float("nan"), 0.0), (1e9, 0.0)],
    )
    def test_values(self, value, expected):
        assert sync_deletions_edits_window(SimpleNamespace(sync_deletions_edits_days=value)) == expected

    def test_missing_attribute_and_mock_read_as_zero(self):
        assert sync_deletions_edits_window(SimpleNamespace()) == 0.0
        assert sync_deletions_edits_window(MagicMock()) == 0.0


def _backup(days):
    backup = TelegramBackup.__new__(TelegramBackup)
    backup.client = MagicMock()
    backup.client.get_messages = AsyncMock(return_value=[])
    backup.config = SimpleNamespace(deletion_mode="soft", sync_deletions_edits_days=days)
    backup.db = MagicMock()
    backup.db.get_messages_sync_data = AsyncMock(return_value={})
    return backup


class TestSyncPassesTheWindow:
    async def test_zero_reads_every_message(self):
        backup = _backup(0)
        await backup._sync_deletions_and_edits(-100, "entity")
        backup.db.get_messages_sync_data.assert_awaited_once_with(-100)

    async def test_window_reads_since_now_minus_days(self):
        backup = _backup(14)
        before = utcnow_naive()
        await backup._sync_deletions_and_edits(-100, "entity")
        after = utcnow_naive()
        (chat_id,), kwargs = backup.db.get_messages_sync_data.await_args
        assert chat_id == -100
        assert before - timedelta(days=14) <= kwargs["since"] <= after - timedelta(days=14)


@pytest.fixture
async def sqlite_adapter(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'telegram_archive.db'}")
    await manager.init()
    try:
        yield DatabaseAdapter(manager)
    finally:
        await manager.close()


class TestAdapterSince:
    async def test_since_keeps_recent_messages_highest_id_first(self, sqlite_adapter):
        now = datetime(2026, 11, 20, 12, 0)
        for message_id, age_days in ((1, 30), (2, 3), (3, 1), (4, 10)):
            await sqlite_adapter.insert_message(
                {"id": message_id, "chat_id": 100, "date": now - timedelta(days=age_days), "text": "t"}
            )
        await sqlite_adapter.insert_message({"id": 9, "chat_id": 200, "date": now, "text": "other chat"})

        everything = await sqlite_adapter.get_messages_sync_data(100)
        recent = await sqlite_adapter.get_messages_sync_data(100, since=now - timedelta(days=7))

        assert set(everything) == {1, 2, 3, 4}
        assert list(recent) == [3, 2]

    async def test_since_still_skips_soft_deleted(self, sqlite_adapter):
        now = datetime(2026, 11, 20, 12, 0)
        await sqlite_adapter.insert_message({"id": 1, "chat_id": 100, "date": now, "text": "t"})
        await sqlite_adapter.insert_message({"id": 2, "chat_id": 100, "date": now, "text": "t"})
        await sqlite_adapter.mark_message_deleted(100, 2)

        assert list(await sqlite_adapter.get_messages_sync_data(100, since=now - timedelta(days=1))) == [1]


class TestBlockedDeletionAdvice:
    def _listener(self, **config):
        listener = TelegramListener.__new__(TelegramListener)
        listener.config = SimpleNamespace(**config)
        return listener

    @pytest.mark.parametrize(
        ("config", "expected"),
        [
            ({"sync_deletions_edits": False}, "SYNC_DELETIONS_EDITS is off"),
            ({"sync_deletions_edits": True, "sync_deletions_edits_days": 0}, "the next backup records them"),
            (
                {"sync_deletions_edits": True, "sync_deletions_edits_days": 14},
                "posted in the last 14 days; older ones only on a full pass",
            ),
        ],
    )
    def test_recovery_hint_follows_the_settings(self, config, expected, caplog):
        with caplog.at_level(logging.WARNING, logger="src.listener"):
            self._listener(**config)._log_blocked_deletions([5011, 5012])
        (record,) = caplog.records
        assert "blocked 2 deletion(s), not applied, message ids: 5011, 5012" in record.getMessage()
        assert expected in record.getMessage()
