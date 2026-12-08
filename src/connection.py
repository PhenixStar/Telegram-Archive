"""
Shared Telegram client connection manager.

This module provides a single TelegramClient instance that can be shared between
the backup and listener components, avoiding session file lock conflicts.

Architecture:
- TelegramConnection owns the single client
- Listener uses it for real-time events
- Backup uses it for fetching message history
- Both work on the same connection without conflicts
"""

import asyncio
import logging
import os
import shutil
import sqlite3

from telethon import TelegramClient
from telethon.errors import FloodPremiumWaitError, FloodWaitError

from .config import Config

logger = logging.getLogger(__name__)


def _get_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("Invalid %s=%r, using default=%d", name, raw, default)
        return default


MAX_FLOOD_RETRIES = _get_int_env("MAX_FLOOD_RETRIES", 5)
MAX_FLOOD_WAIT_SECONDS = _get_int_env("MAX_FLOOD_WAIT_SECONDS", 3600)


async def _call_with_flood_retry(coro_fn, *args, **kwargs):
    """Retry a single async call on FloodWaitError with bounded sleep."""
    retries = 0
    while True:
        try:
            return await coro_fn(*args, **kwargs)
        except (FloodWaitError, FloodPremiumWaitError) as e:
            retries += 1
            if retries > MAX_FLOOD_RETRIES:
                logger.error(
                    "FloodWait: exceeded %d retries on %s", MAX_FLOOD_RETRIES, getattr(coro_fn, "__name__", coro_fn)
                )
                raise
            if e.seconds > MAX_FLOOD_WAIT_SECONDS:
                logger.error(
                    "FloodWait: required wait %ss exceeds MAX_FLOOD_WAIT_SECONDS=%s on %s",
                    e.seconds,
                    MAX_FLOOD_WAIT_SECONDS,
                    getattr(coro_fn, "__name__", coro_fn),
                )
                raise
            wait_seconds = max(0, e.seconds)
            logger.warning(
                "FloodWait: sleeping %ss before retrying %s (retry=%d/%d)",
                wait_seconds,
                getattr(coro_fn, "__name__", coro_fn),
                retries,
                MAX_FLOOD_RETRIES,
            )
            await asyncio.sleep(wait_seconds + 1)


class TelegramConnection:
    """
    Manages a single shared Telegram client connection.

    This solves the session lock conflict between listener and backup by
    ensuring only one TelegramClient instance exists and is shared.

    Usage:
        connection = TelegramConnection(config)
        await connection.connect()

        # Pass to backup and listener
        backup = TelegramBackup(config, db, client=connection.client)
        listener = TelegramListener(config, db, client=connection.client)

        # Both use the same connection
        await backup.backup_all()  # Uses shared client
        await listener.run()       # Uses shared client
    """

    def __init__(self, config: Config):
        """
        Initialize the connection manager.

        Args:
            config: Configuration object with Telegram credentials
        """
        self.config = config
        config.validate_credentials()

        self._client: TelegramClient | None = None
        self._connected = False
        self._me = None
        # One healer at a time. The scheduler drives the scheduled backup job
        # and any reconnect on the SAME event loop, so two coroutines could
        # otherwise reach connect()/ensure_connected() concurrently and run the
        # session-file backup/restore dance and Telethon's connect() against a
        # single session database at once. Serialise both entry points.
        self._connect_lock = asyncio.Lock()

    @property
    def client(self) -> TelegramClient | None:
        """Get the TelegramClient instance."""
        return self._client

    @property
    def is_connected(self) -> bool:
        """Check if connected to Telegram."""
        return self._connected and self._client is not None

    @property
    def me(self):
        """Get the current user info (available after connect)."""
        return self._me

    @staticmethod
    def _session_has_auth(session_file: str) -> bool:
        """Check if a session file contains a non-empty auth_key (i.e. was once authenticated)."""
        try:
            if not os.path.isfile(session_file) or os.path.getsize(session_file) == 0:
                return False
            conn = sqlite3.connect(session_file)
            cur = conn.cursor()
            cur.execute("SELECT auth_key FROM sessions LIMIT 1")
            row = cur.fetchone()
            conn.close()
            return row is not None and row[0] and len(row[0]) > 0
        except Exception:
            return False

    async def connect(self) -> TelegramClient:
        """Public connect entry point, serialised by ``_connect_lock``.

        Kept as a thin wrapper so ``ensure_connected`` (which already holds the
        lock) can reach the same logic via ``_connect_locked`` without a
        non-reentrant re-acquire deadlock.
        """
        async with self._connect_lock:
            return await self._connect_locked()

    async def _connect_locked(self) -> TelegramClient:
        """
        Connect to Telegram and authenticate. Caller must hold ``_connect_lock``.

        Session protection: Telethon's .connect() silently replaces the auth_key
        in the session DB via DH key exchange when the existing key is invalid
        server-side. This means a single failed connect permanently destroys the
        old auth_key. During crash-loops this is catastrophic — the authenticated
        session is replaced with a useless one on the first attempt.

        We guard against this with two backup tiers:
        - `.session.authenticated` — golden backup, only written after successful auth
        - `.session.bak` — pre-connect snapshot, written before every connect attempt

        On auth failure we restore from the golden backup first (known-good state),
        falling back to the pre-connect snapshot.

        Returns:
            The connected TelegramClient instance

        Raises:
            RuntimeError: If session is not authorized
        """
        if self._connected and self._client:
            logger.debug("Already connected to Telegram")
            return self._client

        logger.info("Connecting to Telegram...")
        logger.info(f"Using Telethon session database: {self.config.session_path}.session")

        session_file = self.config.session_path + ".session"
        snapshot_file = self.config.session_path + ".session.bak"
        golden_file = self.config.session_path + ".session.authenticated"

        # Tier 1: if the golden backup exists and the live session lost its auth,
        # restore BEFORE TelegramClient even touches the file.
        if os.path.isfile(golden_file) and not self._session_has_auth(session_file):
            if self._session_has_auth(golden_file):
                logger.warning("Session file has no auth — restoring from authenticated backup")
                shutil.copy2(golden_file, session_file)

        # Tier 2: snapshot the current state before TelegramClient can modify it.
        if self._session_has_auth(session_file):
            shutil.copy2(session_file, snapshot_file)

        self._client = TelegramClient(
            self.config.session_path,
            self.config.api_id,
            self.config.api_hash,
            **self.config.get_telegram_client_kwargs(),
        )

        # Read the saved update state before connect() lets the keepalive
        # overwrite it; listener.connect() loads it after attaching its handlers,
        # so updates missed during a restart are replayed. Listener only.
        if getattr(self.config, "enable_listener", False) is True:
            from .update_state import remember_saved_state

            await remember_saved_state(self._client)

        # Enable WAL mode for session DB to handle concurrent access
        self._enable_wal_mode()

        # Connect to Telegram
        await self._client.connect()

        # Check authorization
        if not await self._client.is_user_authorized():
            await self._client.disconnect()
            # Restore from the best available backup.
            # Golden backup is preferred (known-good); snapshot is the fallback.
            restored = False
            for backup in (golden_file, snapshot_file):
                if self._session_has_auth(backup):
                    logger.warning(f"Auth failed — restoring session from {os.path.basename(backup)}")
                    shutil.copy2(backup, session_file)
                    restored = True
                    break
            if restored:
                logger.info("Session restored. Will retry on next scheduler cycle.")
            logger.error("❌ Session not authorized!")
            logger.error("Log in to Telegram once before the archiver can run:")
            logger.error("  Docker: ./init_auth.bat (Windows) or ./init_auth.sh (Linux/Mac)")
            logger.error("  Any Docker host: run the image once with -it, the same env and volumes,")
            logger.error("    and the command: python -m src auth   (add --qr if the code never arrives)")
            logger.error("  Local:  python -m src.setup_auth")
            logger.error("  Non-interactive: python scripts/auth_noninteractive.py send")
            raise RuntimeError("Session not authorized. Please run authentication setup.")

        self._me = await _call_with_flood_retry(self._client.get_me)
        self._connected = True

        # Auth succeeded — update the golden backup (known-good state).
        # Flush Telethon's WAL to ensure the file is complete before copying.
        try:
            if hasattr(self._client.session, "_conn") and self._client.session._conn:
                self._client.session._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception:
            pass
        shutil.copy2(session_file, golden_file)

        # Do not log the account holder's name or phone — keep account PII out
        # of the logs, matching the rule that keeps chat ids and message text out.
        logger.info("Connected to Telegram")

        return self._client

    def _enable_wal_mode(self) -> None:
        """Enable WAL mode on the SQLite session database for better concurrency."""
        try:
            if hasattr(self._client.session, "_conn"):
                if self._client.session._conn:
                    self._client.session._conn.execute("PRAGMA journal_mode=WAL")
                    self._client.session._conn.execute("PRAGMA busy_timeout=30000")
                    logger.info("Enabled WAL mode for Telethon session database")
        except Exception as e:
            logger.warning(f"Could not enable WAL mode for session DB: {e}")

    async def disconnect(self) -> None:
        """
        Disconnect from Telegram gracefully.

        Note: Telethon has a known issue (LonamiWebs/Telethon#782) where internal
        tasks (_send_loop, _recv_loop) aren't properly cancelled on disconnect,
        causing "Task was destroyed but it is pending" warnings. These are harmless
        and don't affect functionality.
        """
        if self._client and self._connected:
            try:
                await self._client.disconnect()
                # Small delay to allow internal task cleanup
                await asyncio.sleep(0.5)
            except Exception as e:
                # Log but don't fail - disconnect errors during shutdown are expected
                logger.debug(f"Disconnect cleanup: {e}")
            finally:
                self._connected = False
                logger.info("Disconnected from Telegram")

    async def ensure_connected(self) -> TelegramClient:
        """
        Ensure the client is connected, reconnecting if necessary.

        Healing is serialised by ``_connect_lock`` so it can never run the
        session-file dance or Telethon's connect() concurrently with the public
        ``connect()`` on the shared event loop. Because we hold the lock here,
        reconnect goes through ``_connect_locked`` (not ``connect``) to avoid a
        non-reentrant re-acquire deadlock.

        Returns:
            The connected TelegramClient instance
        """
        async with self._connect_lock:
            if not self.is_connected:
                return await self._connect_locked()

            # Check if connection is still alive
            try:
                if not self._client.is_connected():
                    logger.warning("Connection lost, reconnecting...")
                    if getattr(self.config, "enable_listener", False) is not True:
                        # After Telethon gives up reconnecting (a long network
                        # outage), reconnecting the same client restarts its
                        # update loop on stale update state. That loop can fail
                        # on its first difference and disconnect the client
                        # again, which fails the whole run. A fresh client loads
                        # its state from the session file, as a restart does.
                        # With the listener on, the handlers live on this client,
                        # so it is reconnected in place instead.
                        await self._rebuild_client_locked()
                        logger.info("Reconnected")
                        return self._client
                    await self._client.connect()
                    self._me = await _call_with_flood_retry(self._client.get_me)
                    logger.info("Reconnected")
            except Exception as e:
                logger.warning(f"Connection check failed: {e}, reconnecting...")
                await self._rebuild_client_locked()

            return self._client

    async def _rebuild_client_locked(self) -> TelegramClient:
        """Drop the current client and connect a new one. Caller holds ``_connect_lock``."""
        self._connected = False
        if self._client:
            try:
                await self._client.disconnect()
            except Exception:
                pass
        return await self._connect_locked()

    async def __aenter__(self) -> TelegramConnection:
        """Async context manager entry."""
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        """Async context manager exit."""
        await self.disconnect()
