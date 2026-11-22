"""``telegram-archive status``: archive health for cron, exit 0 healthy, 1 not.

Unit tests cover the rules in src/status.py; the CLI tests run the command
against a real SQLite archive in a temporary directory.
"""

import json
import os
from argparse import Namespace
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from src.__main__ import create_parser, run_status
from src.db.adapter import DatabaseAdapter
from src.db.base import DatabaseManager
from src.status import (
    collect_status,
    cron_trigger,
    effective_schedule,
    format_status,
    health_problems,
    listener_is_running,
    previous_fire_times,
)

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)
TZ = ZoneInfo("UTC")


def _status(last_run="2026-11-23T06:00:00Z", in_progress=False, stats_at="2026-11-23T06:30:00", active=False):
    return {
        "backup": {"last_run": last_run, "in_progress": in_progress},
        "stats_calculated_at": stats_at,
        "listener": {
            "active": active,
            "active_since": "2026-11-23T10:00:00" if active else None,
            "last_heartbeat_at": None,
            "last_update_at": None,
            "deletions_blocked": 0 if active else None,
            "last_rate_limit_at": None,
        },
        "archive": {"chats": 2, "messages": 10, "media_files": 3},
        "database": {"backend": "sqlite", "size_bytes": 2048},
    }


class TestHealthProblems:
    def test_healthy(self):
        assert health_problems(_status(), "0 */6 * * *", now=NOW, timezone=TZ) == []

    def test_no_backup_yet(self):
        assert health_problems(_status(last_run=None), "0 */6 * * *", now=NOW, timezone=TZ) == ["no backup has run yet"]

    def test_unfinished_run(self):
        problems = health_problems(_status(stats_at="2026-11-23T05:00:00"), "0 */6 * * *", now=NOW, timezone=TZ)
        assert problems == ["the last backup, started 2026-11-23T06:00:00Z, did not finish"]

    def test_running_now_is_not_unfinished(self):
        status = _status(in_progress=True, stats_at="2026-11-23T05:00:00")
        assert health_problems(status, "0 */6 * * *", now=NOW, timezone=TZ) == []

    def test_one_missed_tick_is_tolerated_two_are_not(self):
        # Ticks at 06:00 and 12:00 since a 00:00 start: the older of the two is missed.
        status = _status(last_run="2026-11-23T00:00:00Z", stats_at="2026-11-23T00:30:00")
        assert len(health_problems(status, "0 */6 * * *", now=NOW, timezone=TZ)) == 1
        assert health_problems(status, "0 */6 * * *", now=NOW - timedelta(hours=1), timezone=TZ) == []

    def test_listener_expected_but_not_running(self):
        problems = health_problems(_status(active=False), "0 */6 * * *", now=NOW, timezone=TZ, listener_expected=True)
        assert problems == ["ENABLE_LISTENER is on but the listener is not running (no heartbeat in 3 minutes)"]
        assert health_problems(_status(active=True), "0 */6 * * *", now=NOW, timezone=TZ, listener_expected=True) == []

    def test_listener_off_ignores_the_listener(self):
        assert health_problems(_status(active=False), "0 */6 * * *", now=NOW, timezone=TZ) == []

    @pytest.mark.parametrize("schedule", ["not a cron", "0 */6 * *", "99 * * * *"])
    def test_invalid_schedule_raises_even_without_a_backup(self, schedule):
        with pytest.raises(ValueError):
            health_problems(_status(last_run=None), schedule, now=NOW, timezone=TZ)


class TestCronTrigger:
    def test_day_of_week_reads_like_the_scheduler(self):
        """The scheduler passes day_of_week straight to CronTrigger, where 0 is Monday."""
        trigger = cron_trigger("0 3 * * 0", TZ)
        fires = previous_fire_times(trigger, NOW)  # 2026-11-23 is a Monday
        assert fires and all(fire.weekday() == 0 for fire in fires)


class TestListenerIsRunning:
    def test_fresh_heartbeat(self):
        beat = (NOW - timedelta(seconds=30)).isoformat()
        assert listener_is_running("2026-11-23T10:00:00", beat, NOW)

    def test_stale_or_missing(self):
        stale = (NOW - timedelta(minutes=4)).isoformat()
        assert not listener_is_running("2026-11-23T10:00:00", stale, NOW)
        assert not listener_is_running("", (NOW - timedelta(seconds=5)).isoformat(), NOW)
        assert not listener_is_running("2026-11-23T10:00:00", None, NOW)
        assert not listener_is_running("2026-11-23T10:00:00", "garbage", NOW)


class TestFormat:
    def test_lines(self):
        text = format_status(_status(active=True), ["x went wrong"])
        assert text.splitlines()[0] == "Archive status: UNHEALTHY"
        assert "Listener:             active since 2026-11-23T10:00:00" in text
        assert "2 chats, 10 messages, 3 media files" in text
        assert "sqlite, 2.0 KB" in text
        assert text.endswith("Problems:\n  - x went wrong")

    def test_healthy_and_not_running(self):
        text = format_status(_status(), [])
        assert text.splitlines()[0] == "Archive status: healthy"
        assert "Listener:             not running" in text


@pytest.fixture
async def adapter(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'telegram_backup.db'}")
    await manager.init()
    try:
        yield DatabaseAdapter(manager)
    finally:
        await manager.close()


class TestCollect:
    async def test_empty_archive(self, adapter):
        status = await collect_status(adapter)
        assert status["backup"] == {"last_run": None, "in_progress": False}
        assert status["listener"]["active"] is False
        assert status["archive"] == {"chats": 0, "messages": 0, "media_files": 0}
        assert status["database"]["backend"] == "sqlite"
        assert status["database"]["size_bytes"] > 0

    async def test_listener_values_are_read(self, adapter):
        await adapter.set_metadata("listener_active_since", "2026-11-23T10:00:00")
        await adapter.set_metadata("listener_heartbeat", datetime.now(UTC).isoformat())
        await adapter.set_metadata("listener_last_update", "2026-11-23T11:59:00+00:00")
        await adapter.set_metadata("listener_deletions_blocked", "4")
        listener = (await collect_status(adapter))["listener"]
        assert listener["active"] is True
        assert listener["last_update_at"] == "2026-11-23T11:59:00+00:00"
        assert listener["deletions_blocked"] == 4
        assert listener["last_rate_limit_at"] is None

    async def test_effective_schedule_prefers_the_viewer_override(self, adapter):
        assert await effective_schedule(adapter, "0 */6 * * *") == "0 */6 * * *"
        await adapter.set_setting("backup.schedule", "*/30 * * * *")
        assert await effective_schedule(adapter, "0 */6 * * *") == "*/30 * * * *"


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


@pytest.fixture
def archive_env(tmp_path):
    env = {
        "BACKUP_PATH": str(tmp_path / "backups"),
        "DATABASE_PATH": str(tmp_path / "telegram_backup.db"),
        "CHAT_TYPES": "private",
        "SCHEDULE": "0 */6 * * *",
    }
    with patch.dict(os.environ, env, clear=True):
        yield tmp_path / "telegram_backup.db"


async def _seed(db_path, **metadata):
    manager = DatabaseManager(f"sqlite:///{db_path}")
    await manager.init()
    try:
        adapter = DatabaseAdapter(manager)
        for key, value in metadata.items():
            await adapter.set_metadata(key, value)
    finally:
        await manager.close()


class TestCommand:
    def test_parser_has_status_with_json(self):
        args = create_parser().parse_args(["status", "--json"])
        assert args.command == "status" and args.json is True

    async def test_fresh_archive_is_unhealthy_exit_1(self, archive_env, capsys):
        assert await run_status(Namespace(json=False)) == 1
        out = capsys.readouterr().out
        assert out.startswith("Archive status: UNHEALTHY")
        assert "no backup has run yet" in out

    async def test_healthy_archive_exit_0_json(self, archive_env, capsys):
        start = datetime.now(UTC) - timedelta(minutes=10)
        await _seed(
            archive_env,
            last_backup_time=start.replace(tzinfo=None).isoformat() + "Z",
            stats_calculated_at=(start + timedelta(minutes=5)).replace(tzinfo=None).isoformat(),
            backup_in_progress="0",
        )
        with patch("src.status.datetime") as fake_datetime:
            # Keep "now" just after the run so the 6-hour schedule has not ticked twice.
            fake_datetime.now.return_value = start + timedelta(minutes=10)
            fake_datetime.fromisoformat = datetime.fromisoformat
            code = await run_status(Namespace(json=True))
        payload = json.loads(capsys.readouterr().out)
        assert code == 0
        assert payload["healthy"] is True and payload["problems"] == []
        assert payload["schedule"] == "0 */6 * * *"
        assert payload["listener"]["active"] is False

    async def test_listener_on_but_silent_is_unhealthy(self, archive_env, capsys):
        start = datetime.now(UTC) - timedelta(minutes=10)
        await _seed(
            archive_env,
            last_backup_time=start.replace(tzinfo=None).isoformat() + "Z",
            stats_calculated_at=(start + timedelta(minutes=5)).replace(tzinfo=None).isoformat(),
            listener_active_since="2026-11-23T10:00:00",
            listener_heartbeat=(datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        )
        with patch.dict(os.environ, {"ENABLE_LISTENER": "true", "SCHEDULE": "* * * * *"}):
            # Every-minute schedule: the run 10 minutes ago also counts as missed.
            assert await run_status(Namespace(json=True)) == 1
        problems = json.loads(capsys.readouterr().out)["problems"]
        assert any("listener is not running" in p for p in problems)

    async def test_invalid_schedule_is_status_failed_exit_1(self, archive_env, capsys):
        with patch.dict(os.environ, {"SCHEDULE": "bogus"}):
            assert await run_status(Namespace(json=False)) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.startswith("Status failed: ")
