"""Is the archive healthy right now: the answer behind ``telegram-archive status``.

``collect_status`` reads the payload from the database: the last backup run,
the listener's liveness and counters, the cached archive counts and the
database size. ``health_problems`` reads that payload against the effective
backup schedule and ``ENABLE_LISTENER``. Counts and timestamps only: never
chat ids, titles or content.

The fork runs one archive per stack, so every key is a plain metadata key
(``last_backup_time``, ``listener_heartbeat``, ...), with no account suffix.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from datetime import tzinfo

    from .db.adapter import DatabaseAdapter

# A running listener stamps ``listener_heartbeat`` every 30 seconds
# (listener.py ``_heartbeat_loop``). It counts as running only while that stamp
# is this fresh: ``listener_active_since`` is cleared on a clean stop only, so
# a killed container, an out-of-memory kill or a power cut leaves it set.
# Three missed beats and some slack.
LISTENER_HEARTBEAT_MAX_AGE = timedelta(minutes=3)

# How far back to look for the schedule's last two runs. The first window
# that holds two is used, so a frequent schedule never walks a long one.
_LOOKBACK_WINDOWS = (timedelta(hours=1), timedelta(days=1), timedelta(days=32), timedelta(days=3700))

# The viewer can override SCHEDULE from its settings page; the scheduler then
# runs on this app_settings value instead (scheduler.py _check_schedule_settings).
SCHEDULE_OVERRIDE_SETTING = "backup.schedule"


async def collect_status(db: DatabaseAdapter) -> dict[str, Any]:
    """Last backup run, listener liveness, cached counts, stats freshness, database size."""
    cached = await db.get_cached_statistics()
    return {
        "backup": {
            "last_run": await db.get_metadata("last_backup_time"),
            "in_progress": (await db.get_metadata("backup_in_progress")) == "1",
        },
        "stats_calculated_at": await db.get_metadata("stats_calculated_at"),
        "listener": await listener_state(db),
        "archive": {
            "chats": int(cached.get("chats") or 0),
            "messages": int(cached.get("messages") or 0),
            "media_files": int(cached.get("media_files") or 0),
        },
        "database": {
            "backend": "sqlite" if db.db_manager._is_sqlite else "postgresql",
            "size_bytes": await database_size_bytes(db),
        },
    }


async def listener_state(db: DatabaseAdapter) -> dict[str, Any]:
    """The listener: running or not, since when, and what it last saw.

    ``active_since`` is kept when the listener is not active: a start time with
    no fresh heartbeat is a listener that stopped without shutting down.
    ``last_update_at`` is when the listener last handled any Telegram update,
    written with the heartbeat, so it can lag by up to 30 seconds.
    ``deletions_blocked`` counts the deletions the rate limiter refused since
    the listener last started, and ``last_rate_limit_at`` is when the limiter
    last tripped (kept across restarts). Each is None until the listener wrote it.
    """
    since = await db.get_metadata("listener_active_since")
    heartbeat = await db.get_metadata("listener_heartbeat")
    last_update = await db.get_metadata("listener_last_update")
    blocked = await db.get_metadata("listener_deletions_blocked")
    last_rate_limit = await db.get_metadata("listener_last_rate_limit")
    return {
        "active": listener_is_running(since, heartbeat),
        "active_since": since or None,
        "last_heartbeat_at": heartbeat or None,
        "last_update_at": last_update or None,
        "deletions_blocked": int(blocked) if blocked and blocked.isdigit() else None,
        "last_rate_limit_at": last_rate_limit or None,
    }


def listener_is_running(since: str | None, heartbeat: str | None, now: datetime | None = None) -> bool:
    """A listener started (``since`` set) and stamped its heartbeat within the last three minutes."""
    if not since or not heartbeat:
        return False
    try:
        beat = parse_utc(heartbeat)
    except ValueError:
        return False
    return beat is not None and beat >= (now or datetime.now(UTC)) - LISTENER_HEARTBEAT_MAX_AGE


async def database_size_bytes(db: DatabaseAdapter) -> int | None:
    """Best-effort on-disk size of the archive database; None when it cannot be told.

    SQLite: the database file's size. PostgreSQL: ``pg_database_size()``.
    """
    from sqlalchemy import text

    try:
        if db.db_manager._is_sqlite:
            _, sep, path = db.db_manager.database_url.partition(":///")
            if not sep or not path or path.startswith(":memory:"):
                return None
            return os.path.getsize(path)
        async with db.db_manager.async_session_factory() as session:
            result = await session.execute(text("SELECT pg_database_size(current_database())"))
            return int(result.scalar())
    except Exception:
        return None


async def effective_schedule(db: DatabaseAdapter, schedule: str) -> str:
    """The cron string the scheduler runs on: the viewer's override, else ``SCHEDULE``."""
    override = await db.get_setting(SCHEDULE_OVERRIDE_SETTING)
    return override.strip() if override and override.strip() else schedule


def parse_utc(value: str | None) -> datetime | None:
    """A stored timestamp as an aware UTC datetime. Both stored forms are UTC, with or without a Z."""
    if value is None:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def cron_trigger(schedule: str, timezone: tzinfo | None = None):
    """``schedule`` as the scheduler builds it (five fields, APScheduler field semantics).

    Built field by field like scheduler.py, not with ``from_crontab``: the two
    read day-of-week numbers differently (``CronTrigger(day_of_week="0")`` is
    Monday, crontab's 0 is Sunday). Raises ValueError for an invalid string.
    """
    from apscheduler.triggers.cron import CronTrigger

    parts = schedule.split()
    if len(parts) != 5:
        raise ValueError(f"invalid SCHEDULE {schedule!r}: expected 'minute hour day month day_of_week'")
    minute, hour, day, month, day_of_week = parts
    return CronTrigger(minute=minute, hour=hour, day=day, month=month, day_of_week=day_of_week, timezone=timezone)


def previous_fire_times(trigger: Any, now: datetime, count: int = 2) -> list[datetime]:
    """The last ``count`` times ``trigger`` fired at or before ``now``, oldest first.

    Empty when the schedule has not fired ``count`` times in the longest window.
    """
    for window in _LOOKBACK_WINDOWS:
        fires: list[datetime] = []
        fire = trigger.get_next_fire_time(None, now - window)
        while fire is not None and fire <= now:
            fires.append(fire)
            fire = trigger.get_next_fire_time(fire, fire + timedelta(microseconds=1))
        if len(fires) >= count:
            return fires[-count:]
    return []


def health_problems(
    status: dict[str, Any],
    schedule: str,
    now: datetime | None = None,
    timezone: tzinfo | None = None,
    listener_expected: bool = False,
) -> list[str]:
    """Why the archive is unhealthy, one sentence per reason. Empty means healthy.

    Four reasons, all read from the status payload:

    - no backup has ever started;
    - the last backup did not finish: it is not running, and the statistics it
      writes after its message sweep are older than its start;
    - the schedule missed a run: it has fired twice since the last backup
      started. One missed tick is tolerated, because a tick that arrives while a
      run is still going is skipped;
    - ``listener_expected`` (ENABLE_LISTENER=true) and the listener is not
      running: no heartbeat in the last three minutes, so a stopped listener,
      a stopped backup process and a killed container all show here quickly.

    The statistics are written after the message sweep and before media
    verification, so a failure in that later step is not reported; the logs are
    the signal for it. The viewer also refreshes the statistics (daily, and on
    demand), so a refresh after a failed run hides that failure until the next
    run starts.

    ``timezone`` defaults to the local zone, the one the scheduler uses.
    """
    # Parsed first, so an invalid schedule raises even before any backup has run.
    trigger = cron_trigger(schedule, timezone)

    backup = status["backup"]
    last_run = parse_utc(backup["last_run"])
    if last_run is None:
        return ["no backup has run yet"]

    problems = []
    if not backup["in_progress"]:
        stats_at = parse_utc(status["stats_calculated_at"])
        if stats_at is None or stats_at < last_run:
            problems.append(f"the last backup, started {backup['last_run']}, did not finish")

    fires = previous_fire_times(trigger, now or datetime.now(UTC))
    if fires and last_run < fires[0]:
        problems.append(
            f"no backup has started since the run the schedule ({schedule}) expected at "
            f"{fires[0].astimezone(UTC).isoformat()}"
        )
    if listener_expected and not status["listener"]["active"]:
        problems.append("ENABLE_LISTENER is on but the listener is not running (no heartbeat in 3 minutes)")
    return problems


def _format_bytes(size: int | None) -> str:
    if size is None:
        return "size unknown"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024:
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def format_status(status: dict[str, Any], problems: list[str]) -> str:
    """The status as a few plain lines for a terminal."""
    backup = status["backup"]
    running = " (running now)" if backup["in_progress"] else ""
    listener = status["listener"]
    if listener["active"]:
        state = f"active since {listener['active_since']}"
        state += f", last update {listener['last_update_at'] or 'never'}"
        state += f", deletions blocked {listener['deletions_blocked'] or 0}"
    else:
        state = "not running"
    archive = status["archive"]
    database = status["database"]
    lines = [
        f"Archive status: {'UNHEALTHY' if problems else 'healthy'}",
        f"  Last backup started:  {backup['last_run'] or 'never'}{running}",
        f"  Statistics updated:   {status['stats_calculated_at'] or 'never'}",
        f"  Listener:             {state}",
        f"  Archive:              {archive['chats']} chats, {archive['messages']} messages, "
        f"{archive['media_files']} media files",
        f"  Database:             {database['backend']}, {_format_bytes(database['size_bytes'])}",
    ]
    if problems:
        lines.append("Problems:")
        lines.extend(f"  - {problem}" for problem in problems)
    return "\n".join(lines)
