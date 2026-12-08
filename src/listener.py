"""
Real-time event listener for Telegram message edits and deletions.
Catches events as they happen and updates the local database immediately.

Safety features:
- LISTEN_EDITS: Apply text edits (default: true, safe)
- LISTEN_DELETIONS: Delete messages (default: false, opt-in mirror mode)
- Mass operation detection: Blocks bulk deletions to protect data

Mass operation protection is rate limiting, not buffering, and covers
deletions only. An edit keeps the earlier text and its formatting as a
version, so edits are never limited. Deletions under the threshold are
applied immediately; disable LISTEN_DELETIONS to guarantee Telegram deletions
never remove archived messages.
"""

import asyncio
import json
import logging
import os
import time
import weakref
from collections import deque
from datetime import UTC, datetime, timedelta
from typing import Any

from telethon import TelegramClient, events
from telethon.tl.types import (
    MessageMediaContact,
    MessageMediaDocument,
    MessageMediaGeo,
    MessageMediaPhoto,
    MessageMediaPoll,
    UpdateMessagePoll,
    UpdatePinnedChannelMessages,
    UpdatePinnedMessages,
    User,
)
from telethon.utils import get_peer_id

from .avatar_utils import get_avatar_paths
from .backup_media import media_download_allowed
from .downloaded_video_thumbnails import store_downloaded_video_thumbnail
from .config import Config, sync_deletions_edits_older_budget, sync_deletions_edits_window
from .custom_emoji import (
    CUSTOM_EMOJI_BATCH,
    fetch_custom_emoji,
    note_entities_custom_emoji,
    note_message_custom_emoji,
)
from .db import DatabaseAdapter, create_adapter
from .media_integrity import check_complete_download, declared_document_size, visible_media_root
from .message_utils import (
    account_deleted,
    compute_file_hash,
    download_and_shard_media,
    extract_extended_media_details,
    extract_media_poll,
    extract_poll_state,
    extract_topic_id,
    extract_webpage_preview,
    finalize_atomic_download,
    media_file_id,
    media_read_date,
    message_edit_hide,
    message_formatting,
    sanitize_media_filename,
    sender_display_name,
    utcnow_naive,
)
from .realtime import NotificationType, RealtimeNotifier
from .rich_message import effective_message_text
from .telegram_backup import call_with_flood_retry, complete_rich_message
from .update_state import remember_saved_state, resume_saved_state

logger = logging.getLogger(__name__)

# How often a running listener stamps ``listener_heartbeat`` (and any changed
# listener state) in the metadata table. ``telegram-archive status`` counts a
# listener as running only while that stamp is fresh (src/status.py).
LISTENER_HEARTBEAT_SECONDS = 30

# How often a running listener fetches the pictures of custom emoji it noted
# (a reaction or text with one the archive had not seen). One indexed read
# when nothing is new; otherwise one request for up to 100.
LISTENER_CUSTOM_EMOJI_SECONDS = 5 * 60

# The UpdateMessagePoll lookup cache (TelegramListener._poll_messages): how many
# polls it holds, and how long a poll not found in the archive is not looked up
# again.
POLL_LOOKUP_CACHE_SIZE = 4096
POLL_LOOKUP_MISS_SECONDS = 600

# The media fields an edit frame carries: the messages API's nested media row.
_FRAME_MEDIA_KEYS = ("id", "type", "file_path", "file_name", "file_size", "mime_type", "width", "height", "duration")

# The bytes an edit frame's data may take with its entities and its media.
# PostgreSQL's NOTIFY payload stops at 8000 bytes, and the frame adds its
# envelope. The notifier cuts a text over this many characters.
_EDIT_FRAME_BUDGET = 6000
_NOTIFY_TEXT_LIMIT = 500


def _bounded_edit_frame(frame: dict) -> dict:
    """``frame`` without the optional keys that would not fit a NOTIFY payload.

    Entities describe the whole text, so a text the notifier will cut goes
    without them; then entities, then media, are dropped while the frame is
    over ``_EDIT_FRAME_BUDGET``. The viewer keeps what it shows for a missing
    key until its next refresh. The text is never dropped.
    """
    frame = dict(frame)
    if len(frame.get("new_text") or "") > _NOTIFY_TEXT_LIMIT:
        frame.pop("entities", None)
    for key in ("entities", "media"):
        if key in frame and len(json.dumps(frame, default=str).encode("utf-8")) > _EDIT_FRAME_BUDGET:
            frame.pop(key)
    return frame


class MassOperationProtector:
    """
    Rate-limiting protection against mass deletions.

    Only deletions pass through it. Edits are never rate limited: an edit keeps
    the earlier text and its formatting as a version, and Telegram sends many
    reaction changes as edit events, which would use up the budget and drop
    real text edits.

    HOW IT WORKS:
    - Uses a sliding time window to count operations per chat
    - Operations are applied IMMEDIATELY if under threshold
    - Once threshold exceeded, chat is blocked for remainder of window

    PARAMETERS:
    - THRESHOLD (default 10): Max operations allowed in the time window
    - WINDOW_SECONDS (default 30): Sliding time window for counting operations

    EXAMPLE:
    - User deletes 2 messages → both applied immediately ✓
    - User deletes 10 messages over 30s → all applied ✓
    - Attacker deletes 50 messages in 10s → first 10 applied, remaining 40 blocked ✓

    This provides RATE LIMITING - normal usage works, mass attacks are capped.
    For zero deletions from backup, disable LISTEN_DELETIONS entirely.
    """

    def __init__(
        self,
        threshold: int = 10,
        window_seconds: int = 30,
        buffer_delay_seconds: float = 2.0,  # DEPRECATED: kept for config compatibility
    ):
        """
        Args:
            threshold: Max operations allowed per chat in the time window
            window_seconds: Sliding window for counting operations
            buffer_delay_seconds: DEPRECATED - no longer used, operations apply immediately
        """
        self.threshold = threshold
        self.window_seconds = window_seconds
        self.window = timedelta(seconds=window_seconds)

        # Operation history for sliding window: {chat_id: deque of timestamps}
        self._operation_history: dict[int, deque[datetime]] = {}

        # Blocked chats: {chat_id: (blocked_until, reason, blocked_count)}
        self._blocked: dict[int, tuple[datetime, str, int]] = {}

        self._running = False

        # Statistics
        self.stats = {
            "operations_applied": 0,
            "operations_blocked": 0,
            "rate_limits_triggered": 0,
            "chats_rate_limited": set(),
        }
        # When the limiter last tripped (UTC), for monitoring (listener_last_rate_limit).
        self.last_trip_at: datetime | None = None

    def start(self):
        """Start the protector."""
        self._running = True
        logger.info(f"🛡️ Rate limiter active: max {self.threshold} ops per {self.window_seconds}s per chat")

    async def stop(self):
        """Stop the protector."""
        self._running = False

    def is_blocked(self, chat_id: int) -> tuple[bool, str]:
        """Check if a chat is currently rate-limited."""
        if chat_id in self._blocked:
            blocked_until, reason, _ = self._blocked[chat_id]
            if datetime.now() < blocked_until:
                return True, reason
            else:
                # Block expired
                del self._blocked[chat_id]
                logger.info(f"🔓 Rate limit expired for chat {chat_id}")
        return False, ""

    def _count_ops_in_window(self, chat_id: int) -> int:
        """Count operations in the sliding time window for a chat."""
        if chat_id not in self._operation_history:
            return 0

        now = datetime.now()
        cutoff = now - self.window

        # Clean old entries and count
        history = self._operation_history[chat_id]
        while history and history[0] < cutoff:
            history.popleft()

        return len(history)

    def _record_operation(self, chat_id: int):
        """Record an operation timestamp for sliding window tracking."""
        if chat_id not in self._operation_history:
            self._operation_history[chat_id] = deque()
        self._operation_history[chat_id].append(datetime.now())

    def check_operation(self, chat_id: int, operation_type: str) -> tuple[bool, str]:
        """
        Check if an operation should be allowed.

        Returns (allowed, reason):
            - (True, "allowed") if operation can proceed
            - (False, reason) if chat is rate-limited
        """
        # Check if already blocked
        blocked, reason = self.is_blocked(chat_id)
        if blocked:
            self.stats["operations_blocked"] += 1
            # Count it against the chat's block too, or the shutdown summary
            # reports only the operations that tripped the limit.
            blocked_until, block_reason, blocked_count = self._blocked[chat_id]
            self._blocked[chat_id] = (blocked_until, block_reason, blocked_count + 1)
            return False, f"RATE LIMITED: {reason}"

        # Record this operation
        self._record_operation(chat_id)

        # Check sliding window
        ops_in_window = self._count_ops_in_window(chat_id)

        if ops_in_window > self.threshold:
            # Rate limit triggered - block further operations
            block_until = datetime.now() + self.window
            reason = f"Rate limit: {ops_in_window} {operation_type}s in {self.window_seconds}s (max: {self.threshold})"
            self._blocked[chat_id] = (block_until, reason, ops_in_window - self.threshold)

            # Update stats
            self.stats["rate_limits_triggered"] += 1
            self.stats["operations_blocked"] += 1
            self.stats["chats_rate_limited"].add(chat_id)
            self.last_trip_at = datetime.now(UTC)

            logger.warning("=" * 70)
            logger.warning("🛡️ RATE LIMIT TRIGGERED")
            logger.warning(f"   Chat: {chat_id}")
            logger.warning(f"   Operation type: {operation_type}")
            logger.warning(f"   Operations in {self.window_seconds}s: {ops_in_window} (max: {self.threshold})")
            logger.warning(f"   First {self.threshold} were applied, remaining blocked")
            logger.warning(f"   Chat blocked until: {block_until}")
            logger.warning("=" * 70)

            return False, reason

        # Operation allowed
        self.stats["operations_applied"] += 1
        return True, "allowed"

    def get_stats(self) -> dict[str, Any]:
        """Get rate limiter statistics."""
        return {
            "operations_applied": self.stats["operations_applied"],
            "operations_blocked": self.stats["operations_blocked"],
            "rate_limits_triggered": self.stats["rate_limits_triggered"],
            "chats_rate_limited": len(self.stats["chats_rate_limited"]),
            "currently_blocked": len([c for c in self._blocked if datetime.now() < self._blocked[c][0]]),
        }

    def get_blocked_chats(self) -> dict[int, tuple[str, int]]:
        """Get currently rate-limited chats."""
        now = datetime.now()
        return {
            chat_id: (reason, blocked_count)
            for chat_id, (blocked_until, reason, blocked_count) in self._blocked.items()
            if now < blocked_until
        }


class TelegramListener:
    """
    Real-time event listener for Telegram.

    Catches message edits and deletions as they happen and updates the database.
    Designed to run alongside the scheduled backup process.

    RATE LIMITING PROTECTION:
    Uses a sliding window to limit deletions per chat. Edits are not limited,
    since an edit keeps the earlier text and its formatting as a version.
    Normal usage (deleting
    a few messages) works instantly. Mass operations (deleting 50+ messages)
    are blocked after the threshold, protecting most of your backup.

    Example: threshold=10, window=30s
    - Delete 2 messages → both applied ✓
    - Delete 50 messages in 10s → first 10 applied, remaining 40 blocked ✓

    Safety features:
    - LISTEN_EDITS: Only sync edits if enabled (default: true)
    - LISTEN_DELETIONS: Sync deletions with rate limiting (default: true)
    - For zero deletions from backup, set LISTEN_DELETIONS=false
    """

    def __init__(self, config: Config, db: DatabaseAdapter, client: TelegramClient | None = None):
        """
        Initialize the listener.

        Args:
            config: Configuration object
            db: Database adapter (must be initialized)
            client: Optional existing TelegramClient to use (for shared connection).
                   If not provided, will create a new client in connect().
        """
        self.config = config
        self.config.validate_credentials()
        self.db = db
        self.client: TelegramClient | None = client
        self._owns_client = client is None  # Track if we created the client
        self._running = False
        self._tracked_chat_ids: set[int] = set()
        # Supergroups adopted via FOLLOW_CHAT_MIGRATIONS (#228). Kept as a
        # dedicated set (not just folded into _tracked_chat_ids) so whitelist
        # mode — which ignores _tracked_chat_ids — can still process them.
        self._followed_live: set[int] = set()

        # Zero-footprint mass operation protection
        self._protector = MassOperationProtector(
            threshold=config.mass_operation_threshold,
            window_seconds=config.mass_operation_window_seconds,
            buffer_delay_seconds=config.mass_operation_buffer_delay,
        )

        # Background task for processing buffered operations
        self._processor_task: asyncio.Task | None = None

        # Real-time notifier for viewer WebSocket updates
        self._notifier: RealtimeNotifier | None = None

        # Stamps listener_heartbeat while run() runs (see _heartbeat_loop).
        self._heartbeat_task: asyncio.Task | None = None
        # Fetches the pictures of new custom emoji while run() runs (_custom_emoji_loop).
        self._custom_emoji_task: asyncio.Task | None = None
        # When any handler last ran (UTC). Kept in memory and written with the
        # heartbeat, so a busy chat costs no extra database write.
        self._last_update_at: datetime | None = None
        # The listener state values last written by _write_listener_state.
        self._written_state: dict[str, str] = {}

        # UpdateMessagePoll names a poll, not a message. poll id -> (expiry on the
        # monotonic clock or None, the archived (chat_id, message_id,
        # reply_to_top_id) that hold it; the topic keeps SKIP_TOPIC_IDS in force).
        # Finding a poll scans the messages table, so the answer is kept: a found
        # poll until it leaves the cache, a poll not archived (yet) for
        # POLL_LOOKUP_MISS_SECONDS.
        self._poll_messages: dict[int, tuple[float | None, list[tuple[int, int, int | None]]]] = {}
        # One lock per message for the handlers that write its media (_message_media_lock).
        self._media_locks: weakref.WeakValueDictionary = weakref.WeakValueDictionary()

        # Statistics
        self.stats = {
            "edits_received": 0,
            "edits_applied": 0,
            "edits_skipped": 0,  # No-op edits (already current / older evidence)
            # Edits of a message the archive had not stored yet, stored through
            # the new-message path. No live frame for them.
            "edits_stored_as_new": 0,
            "snapshots_kept": 0,  # Later poll or link-preview states kept (message_snapshots)
            "deletions_received": 0,
            "deletions_applied": 0,
            "deletions_skipped": 0,  # Skipped due to LISTEN_DELETIONS=false
            "deletions_blocked": 0,  # Refused by the rate limiter, not applied
            "new_messages_received": 0,
            "new_messages_saved": 0,
            "bursts_intercepted": 0,
            "operations_discarded": 0,
            "errors": 0,
            "start_time": None,
        }

        # Log safety settings
        logger.info("=" * 70)
        logger.info("🛡️ TelegramListener initialized with ZERO-FOOTPRINT PROTECTION")
        logger.info("=" * 70)
        logger.info(f"  LISTEN_EDITS: {config.listen_edits}")
        if config.listen_deletions:
            logger.warning("  ⚠️ LISTEN_DELETIONS: true - Deletions will be processed (with protection)")
            logger.info(f"  DELETION_MODE: {getattr(config, 'deletion_mode', 'soft')}")
        else:
            logger.info("  LISTEN_DELETIONS: false (backup fully protected)")
        if config.listen_new_messages:
            logger.info("  LISTEN_NEW_MESSAGES: true - New messages saved in real-time!")
            if config.listen_new_messages_media:
                logger.info("  LISTEN_NEW_MESSAGES_MEDIA: true - Media downloaded immediately!")
            else:
                logger.info("  LISTEN_NEW_MESSAGES_MEDIA: false (media on scheduled backup)")
        else:
            logger.info("  LISTEN_NEW_MESSAGES: false (saved on scheduled backup)")
        if config.skip_topic_ids:
            total = sum(len(t) for t in config.skip_topic_ids.values())
            logger.info(f"  SKIP_TOPIC_IDS: {total} topic(s) excluded across {len(config.skip_topic_ids)} chat(s)")
        logger.info(f"  Protection threshold: {config.mass_operation_threshold} ops triggers block")
        logger.info(f"  Protection window: {config.mass_operation_window_seconds}s")
        logger.info(f"  Buffer delay: {config.mass_operation_buffer_delay}s (operations held before applying)")
        logger.info("=" * 70)

    @classmethod
    async def create(cls, config: Config, client: TelegramClient | None = None) -> TelegramListener:
        """
        Factory method to create TelegramListener with initialized database.

        Args:
            config: Configuration object
            client: Optional existing TelegramClient to use (for shared connection)

        Returns:
            Initialized TelegramListener instance
        """
        db = await create_adapter()
        return cls(config, db, client=client)

    async def connect(self) -> None:
        """
        Connect to Telegram and set up event handlers.

        If a client was provided in __init__, verifies it's connected.
        Otherwise, creates a new client and connects.
        """
        # If using shared client, just verify it's connected
        if self.client is not None and not self._owns_client:
            if not self.client.is_connected():
                raise RuntimeError("Shared client is not connected")
            await self.client.get_me()  # confirm the session is authorized
            logger.info("Connected to Telegram")
        else:
            # Create new client
            logger.info(f"Using Telethon session database: {self.config.session_path}.session")
            self.client = TelegramClient(
                self.config.session_path,
                self.config.api_id,
                self.config.api_hash,
                **self.config.get_telegram_client_kwargs(),
            )
            self._owns_client = True
            # Before connect(): Telethon's keepalive overwrites the saved update state.
            await remember_saved_state(self.client)

            # Connect and authenticate
            await self.client.connect()

            if not await self.client.is_user_authorized():
                logger.error("❌ Session not authorized!")
                logger.error("Please run the authentication setup first.")
                raise RuntimeError("Session not authorized. Please run authentication setup.")

            await self.client.get_me()  # confirm the session is authorized
            logger.info("Connected to Telegram")

        # Load tracked chat IDs from database
        await self._load_tracked_chats()

        # Initialize real-time notifier (auto-detects PostgreSQL vs SQLite)
        from .db import get_db_manager

        db_manager_instance = await get_db_manager()
        self._notifier = RealtimeNotifier(db_manager_instance)
        await self._notifier.init()
        logger.info("Real-time notifier initialized")

        # Register event handlers
        self._register_handlers()

        logger.info("Event handlers registered")

        # Ask Telegram for what this client missed, now that every handler is
        # attached. On the client's first listener start the difference begins
        # from the update state saved in the session file, so edits and
        # deletions made while the process was down are replayed through the
        # handlers above (deletions still need LISTEN_DELETIONS=true and count
        # against the rate limiter). A TooLong answer drops the gap;
        # update_state logs it, and SYNC_DELETIONS_EDITS recovers it.
        await resume_saved_state(self.client)
        await self.client.catch_up()
        logger.info("Catch-up requested")

    async def _load_tracked_chats(self) -> None:
        """Load list of chat IDs we're backing up (to filter events)."""
        try:
            chats = await self.db.get_all_chats()
            self._tracked_chat_ids = {chat["id"] for chat in chats}
            # Supergroups adopted via FOLLOW_CHAT_MIGRATIONS (#228): keep them in
            # a dedicated set AND fold into the type-based tracked set, so the new
            # supergroup is captured live from listener start (even before its chat
            # row is persisted) in BOTH whitelist and type-based modes.
            self._followed_live = await self._load_followed_migration_ids()
            self._tracked_chat_ids |= self._followed_live
            logger.info(f"Tracking {len(self._tracked_chat_ids)} chats for real-time updates")
        except Exception as e:
            # Keep the last good set (#339): the scheduler reloads this after
            # every backup, so blanking it on a transient SQLite lock blip
            # would make the listener archive nothing until the next reload.
            logger.warning(
                f"Could not reload tracked chats, keeping {len(self._tracked_chat_ids)} previously tracked: {e}"
            )

    async def _load_followed_migration_ids(self) -> set[int]:
        """Read adopted-supergroup ids from the metadata KV (#228).

        Empty unless FOLLOW_CHAT_MIGRATIONS is on. Never raises — a missing or
        malformed value degrades to an empty set.
        """
        if not getattr(self.config, "follow_chat_migrations", False):
            return set()
        try:
            raw = await self.db.get_metadata("followed_migrations")
        except Exception as e:
            logger.warning(f"Could not load followed migrations: {type(e).__name__}")
            return set()
        if not raw:
            return set()
        try:
            loaded = json.loads(raw)
        except (ValueError, TypeError):
            logger.warning("Malformed followed_migrations metadata; ignoring")
            return set()
        if isinstance(loaded, list):
            return {x for x in loaded if isinstance(x, int)}
        return set()

    def _get_marked_id(self, entity_or_peer) -> int:
        """
        Get the marked ID for an entity (with -100 prefix for channels/supergroups).
        """
        try:
            return get_peer_id(entity_or_peer)
        except Exception:
            # Fallback for raw IDs
            if hasattr(entity_or_peer, "id"):
                return entity_or_peer.id
            return entity_or_peer

    async def _notify_update(self, notification_type: str, data: dict) -> None:
        """
        Send a real-time notification to the viewer.

        Args:
            notification_type: Type of notification ('edit', 'delete', 'new_message')
            data: Notification data (must include 'chat_id')
        """
        if self._notifier is None:
            return

        try:
            from .realtime import NotificationType

            # Map string types to enum
            type_map = {
                "edit": NotificationType.EDIT,
                "delete": NotificationType.DELETE,
                "new_message": NotificationType.NEW_MESSAGE,
                "pin": NotificationType.PIN,
            }

            nt = type_map.get(notification_type)
            if nt is None:
                logger.warning(f"Unknown notification type: {notification_type}")
                return

            chat_id = data.get("chat_id", 0)
            await self._notifier.notify(nt, chat_id, data)
        except Exception as e:
            logger.debug(f"Failed to send notification: {e}")

    def _get_deletion_mode(self) -> str:
        """Return configured deletion mode, defaulting to soft (keep and mark deleted)."""
        mode = getattr(self.config, "deletion_mode", "soft")
        return "soft" if mode == "soft" else "hard"

    async def _apply_message_deletion(self, chat_id: int, message_id: int) -> None:
        """Apply a Telegram deletion event according to DELETION_MODE."""
        deletion_mode = self._get_deletion_mode()

        if deletion_mode == "soft":
            deleted_at = utcnow_naive()
            await self.db.mark_message_deleted(chat_id, message_id, deleted_at=deleted_at)
            logger.debug(f"🗑️ Deletion marked: msg={message_id}")
            await self._notify_update(
                "delete",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "deletion_mode": "soft",
                    "deleted_at": deleted_at.isoformat(),
                },
            )
            return

        await self.db.delete_message(chat_id, message_id)
        logger.debug(f"🗑️ Deletion applied: msg={message_id}")
        await self._notify_update(
            "delete",
            {"chat_id": chat_id, "message_id": message_id, "deletion_mode": "hard"},
        )

    def _should_process_chat(self, chat_id: int) -> bool:
        """
        Check if we should process events for this chat.

        Two modes:

        MODE 1 - Whitelist Mode (CHAT_IDS is set):
            Only process events for chats explicitly listed in CHAT_IDS, plus
            any supergroup adopted via FOLLOW_CHAT_MIGRATIONS (#228).

        MODE 2 - Type-based Mode:
            Process if:
            - Chat is in our tracked list (backed up at least once), OR
            - Chat matches our backup filters (include lists)
        """
        # MODE 1: Whitelist Mode - CHAT_IDS takes absolute priority. Followed
        # migrations are added explicitly (not via _tracked_chat_ids, which
        # whitelist mode ignores) so a migrated supergroup keeps flowing live.
        if self.config.whitelist_mode:
            return chat_id in self.config.chat_ids or chat_id in self._followed_live

        # MODE 2: Type-based Mode
        # First, check if it's in our tracked chats
        if chat_id in self._tracked_chat_ids:
            return True

        # If not tracked yet, check if it would be backed up based on config
        # We can't determine chat type without fetching the entity, so be conservative
        # and only process if it's in an explicit include list
        if chat_id in self.config.global_include_ids:
            return True
        if chat_id in self.config.private_include_ids:
            return True
        if chat_id in self.config.groups_include_ids:
            return True
        if chat_id in self.config.channels_include_ids:
            return True

        return False

    def _get_chat_type(self, entity) -> str:
        """Determine chat type from Telethon entity."""
        from telethon.tl.types import Channel
        from telethon.tl.types import Chat as TelethonChat
        from telethon.tl.types import User as TelethonUser

        if isinstance(entity, TelethonUser):
            return "private"
        elif isinstance(entity, TelethonChat):
            return "group"
        elif isinstance(entity, Channel):
            return "channel" if not entity.megagroup else "group"
        return "unknown"

    async def _download_avatar(self, entity, chat_id: int) -> None:
        """
        Download the current profile photo/avatar for a chat or user.

        Called when a photo_changed event is detected to immediately
        update the avatar without waiting for the next scheduled backup.
        """
        try:
            avatar_path, _legacy_path = get_avatar_paths(self.config.media_path, entity, chat_id)

            if avatar_path is None:
                logger.debug(f"No avatar set for {chat_id}")
                return

            # lexists short-circuits when an avatar (even a symlink whose
            # target is unreachable from this process) is already on disk,
            # so we don't try to overwrite an archive entry. Mirrors the
            # backup-flow guard in src/telegram_backup.py (issue #143).
            if os.path.lexists(avatar_path):
                if os.path.islink(avatar_path) or os.path.getsize(avatar_path) > 0:
                    return

            result = await self.client.download_profile_photo(entity, file=avatar_path, download_big=False)
            if result:
                logger.info(f"📷 Avatar downloaded: {avatar_path}")
            else:
                logger.debug(f"No avatar available for {chat_id}")
        except Exception as e:
            logger.warning(f"Failed to download avatar for {chat_id}: {e}")

    def _get_media_type(self, media) -> str | None:
        """Get media type as string."""
        if isinstance(media, MessageMediaPhoto):
            return "photo"
        elif isinstance(media, MessageMediaDocument):
            # Check document attributes to determine specific type
            if hasattr(media, "document") and media.document:
                # DocumentEmpty is truthy but has no .attributes; treat it like a missing document
                attributes = getattr(media.document, "attributes", None)
                if attributes is None:
                    return None
                is_animated = False
                for attr in attributes:
                    attr_type = type(attr).__name__
                    if "Animated" in attr_type:
                        is_animated = True
                    if "Video" in attr_type:
                        return "animation" if is_animated else "video"
                    elif "Audio" in attr_type:
                        if hasattr(attr, "voice") and attr.voice:
                            return "voice"
                        return "audio"
                    elif "Sticker" in attr_type:
                        return "sticker"
                if is_animated:
                    return "animation"
                return "document"
            return None  # document reference unavailable (e.g., forwarded from private channel)
        elif isinstance(media, MessageMediaContact):
            return "contact"
        elif isinstance(media, MessageMediaGeo):
            return "geo"
        elif isinstance(media, MessageMediaPoll):
            return "poll"
        return None

    def _get_media_filename(self, message, media_type: str, telegram_file_id: str | None = None) -> str:
        """Generate a filename for media."""
        # Try to get original filename from document
        if hasattr(message.media, "document") and message.media.document:
            for attr in getattr(message.media.document, "attributes", None) or ():
                if hasattr(attr, "file_name") and attr.file_name:
                    # Use Telegram file ID + original name for deduplication
                    if telegram_file_id:
                        return sanitize_media_filename(f"{telegram_file_id}_{attr.file_name}")
                    return sanitize_media_filename(attr.file_name)

        # Generate filename based on type
        extensions = {
            "photo": ".jpg",
            "video": ".mp4",
            "animation": ".mp4",
            "voice": ".ogg",
            "audio": ".mp3",
            "sticker": ".webp",
            "document": "",
        }
        ext = extensions.get(media_type, "")

        if telegram_file_id:
            return f"{telegram_file_id}{ext}"
        return f"{message.id}_{media_type}{ext}"

    async def _download_media(self, message, chat_id: int) -> tuple[str, str, str | None] | None:
        """
        Download media from a message.

        Returns (file_path, file_name, content_hash) if successful, None otherwise.
        """
        media = message.media
        media_type = self._get_media_type(media)

        if not media_type or media_type in ("contact", "geo", "poll"):
            return None  # These don't have downloadable files

        # DOWNLOAD_MEDIA_TYPES / DOWNLOAD_DOCUMENT_MIME_TYPES (opt-in, default
        # OFF), same policy as the scheduled sweep's _process_media: declined
        # here the same way an over-size file already is on this path (no
        # media row -- the scheduled sweep records the metadata-only row on
        # its next pass).
        if not media_download_allowed(self.config, media, media_type):
            logger.debug(f"Skipping filtered media (type: {media_type})")
            return None

        try:
            # Get Telegram's file unique ID for deduplication
            telegram_file_id = None
            if hasattr(media, "photo"):
                telegram_file_id = str(getattr(media.photo, "id", None))
            elif hasattr(media, "document"):
                telegram_file_id = str(getattr(media.document, "id", None))

            # Guard against inaccessible media producing "None" string IDs
            if telegram_file_id == "None":
                telegram_file_id = None

            # Check file size
            file_size = 0
            if hasattr(media, "document") and media.document:
                file_size = getattr(media.document, "size", 0)
            elif hasattr(media, "photo") and media.photo:
                if hasattr(media.photo, "sizes") and media.photo.sizes:
                    largest = max(media.photo.sizes, key=lambda s: getattr(s, "size", 0), default=None)
                    if largest:
                        file_size = getattr(largest, "size", 0)

            max_size = self.config.get_max_media_size_bytes()
            if file_size > max_size:
                logger.debug(f"Skipping large media file: {file_size / 1024 / 1024:.2f} MB")
                return None

            # Create chat-specific media directory
            chat_media_dir = os.path.join(self.config.media_path, str(chat_id))
            os.makedirs(chat_media_dir, exist_ok=True)

            # Generate filename
            file_name = self._get_media_filename(message, media_type, telegram_file_id)
            file_path = os.path.join(chat_media_dir, file_name)

            # Telegram's exact byte count for the file: a download that ends
            # below it stopped early and is refused (removed, no media row),
            # never stored as complete.
            declared = declared_document_size(message)

            # Download with deduplication if enabled
            content_hash = None
            if getattr(self.config, "deduplicate_media", True):
                # Global deduplication: use _shared directory for actual files
                shared_dir = os.path.join(self.config.media_path, "_shared")
                os.makedirs(shared_dir, exist_ok=True)

                async def _download_fn(tmp_path):
                    landed = await call_with_flood_retry(
                        self.client.download_media, message, tmp_path, call_timeout=None
                    )
                    check_complete_download(landed if isinstance(landed, str) and landed else tmp_path, declared)
                    return landed

                shared_file_path, content_hash = await download_and_shard_media(
                    db=self.db,
                    download_coro=_download_fn,
                    shared_dir=shared_dir,
                    chat_media_dir=chat_media_dir,
                    file_name=file_name,
                    file_path=file_path,
                    logger=logger,
                )
                if not shared_file_path and not os.path.lexists(file_path):
                    return None
            else:
                # No deduplication - download directly. lexists short-circuits
                # the download when a symlink is already recorded, even if its
                # target is unreachable.
                if not os.path.lexists(file_path):
                    task_id = id(asyncio.current_task()) if asyncio.current_task() else 0
                    tmp_file_path = f"{file_path}.{os.getpid()}.{task_id}.part"
                    if os.path.exists(tmp_file_path):
                        os.remove(tmp_file_path)
                    actual_path = await call_with_flood_retry(self.client.download_media, message, tmp_file_path, call_timeout=None)
                    check_complete_download(
                        actual_path if isinstance(actual_path, str) and actual_path else tmp_file_path, declared
                    )
                    file_path = finalize_atomic_download(
                        actual_path if isinstance(actual_path, str) else None,
                        tmp_file_path,
                        file_path,
                    )
                    if not file_path or not os.path.exists(file_path):
                        logger.warning("Media download did not produce a file")
                        return None

            # Compute content hash only if not already obtained during dedup
            if not content_hash:
                resolved = file_path
                if os.path.islink(file_path):
                    resolved = os.path.realpath(file_path)
                content_hash = compute_file_hash(resolved) if os.path.exists(resolved) else None

            # The video's 320px still: Telegram's own thumbnail, else an ffmpeg
            # frame. Best effort; the viewer makes one on request otherwise.
            await store_downloaded_video_thumbnail(
                self.client, message, os.path.join(chat_media_dir, file_name), self.config.media_path, media_type
            )

            # Return the path as stored in DB (relative to media root)
            return f"{self.config.media_path}/{chat_id}/{file_name}", file_name, content_hash

        except Exception as e:
            logger.error(f"Error downloading media: {e}")
            return None

    def _log_blocked_deletions(self, message_ids: list[int]) -> None:
        """One WARNING per deletion event the rate limiter refused, with the message ids.

        The archive keeps these messages as they were; only a SYNC_DELETIONS_EDITS
        pass records them.
        """
        days = sync_deletions_edits_window(self.config)
        if self.config.sync_deletions_edits is True and days > 0 and sync_deletions_edits_older_budget(self.config) > 0:
            recovery = (
                f"SYNC_DELETIONS_EDITS is on with SYNC_DELETIONS_EDITS_DAYS={days:g}, so the next backup "
                f"records those posted in the last {days:g} days; older ones when the rotation "
                "(SYNC_DELETIONS_EDITS_OLDER_PER_RUN) reaches them"
            )
        elif self.config.sync_deletions_edits is True and days > 0:
            recovery = (
                f"SYNC_DELETIONS_EDITS is on with SYNC_DELETIONS_EDITS_DAYS={days:g}, so the next backup "
                f"records those posted in the last {days:g} days; older ones only on a full pass "
                "(SYNC_DELETIONS_EDITS_DAYS=0)"
            )
        elif self.config.sync_deletions_edits is True:
            recovery = "SYNC_DELETIONS_EDITS is on, so the next backup records them"
        else:
            recovery = "SYNC_DELETIONS_EDITS is off, so they stay unrecorded; enable it for a backup run to record them"
        logger.warning(
            f"🛡️ Rate limiter blocked {len(message_ids)} deletion(s), not applied, message ids: "
            f"{', '.join(str(message_id) for message_id in message_ids)}. {recovery}"
        )

    async def _heartbeat_loop(self) -> None:
        """Stamp ``listener_heartbeat`` every LISTENER_HEARTBEAT_SECONDS while run() runs.

        ``listener_active_since`` is cleared on a clean stop only, so without the
        stamp a killed container or a power cut would read as a running
        listener. One small write every 30 seconds, no content, plus the
        listener state of ``_write_listener_state`` when it changed.
        """
        while True:
            await self._write_listener_state(heartbeat=True)
            await asyncio.sleep(LISTENER_HEARTBEAT_SECONDS)

    async def _fetch_new_custom_emoji(self) -> dict | None:
        """Fetch the pictures of custom emoji noted since the last run and never tried.

        Without this a custom emoji first seen live stays its fallback
        character until the next backup run. Skipped while a backup run is in
        progress (that run fetches them) and when the media folder is not
        visibly there. Only ids never tried: retries stay with the backup
        runs. Counts only in the log, never raises.
        """
        try:
            media_root = visible_media_root(self.config.media_path)
            if media_root is None or self.client is None:
                return None
            if await self.db.get_metadata("backup_in_progress") == "1":
                return None
            counts = await fetch_custom_emoji(
                self.client,
                self.db,
                media_root,
                call=call_with_flood_retry,
                limit=CUSTOM_EMOJI_BATCH,
                fresh_only=True,
            )
        except Exception as e:
            logger.debug(f"Custom emoji fetch skipped: {type(e).__name__}")
            return None
        if counts["saved"] or counts["failed"] or counts["flood_wait_seconds"]:
            logger.info(
                f"Custom emoji: {counts['saved']} saved, {counts['unavailable']} unavailable, "
                f"{counts['failed']} failed, {counts['deferred']} deferred"
            )
        return counts

    async def _custom_emoji_loop(self) -> None:
        """Run ``_fetch_new_custom_emoji`` every LISTENER_CUSTOM_EMOJI_SECONDS while the listener runs."""
        while True:
            await asyncio.sleep(LISTENER_CUSTOM_EMOJI_SECONDS)
            await self._fetch_new_custom_emoji()

    async def _write_listener_state(self, *, heartbeat: bool) -> None:
        """Write the heartbeat and whatever listener state changed since the last write.

        ``listener_last_update`` is when a handler last ran,
        ``listener_deletions_blocked`` how many deletions the rate limiter
        refused since this listener started, and ``listener_last_rate_limit``
        when it last tripped. src/status.py reads them for
        ``telegram-archive status``. A value is written only when it changed,
        so an idle listener writes the heartbeat alone, and a failed write is
        retried at the next beat.
        """
        values: dict[str, str] = {}
        if self._last_update_at is not None:
            values["listener_last_update"] = self._last_update_at.isoformat()
        values["listener_deletions_blocked"] = str(self.stats["deletions_blocked"])
        if self._protector.last_trip_at is not None:
            values["listener_last_rate_limit"] = self._protector.last_trip_at.isoformat()
        if heartbeat:
            values["listener_heartbeat"] = datetime.now(UTC).isoformat()
        for name, value in values.items():
            if name != "listener_heartbeat" and self._written_state.get(name) == value:
                continue
            try:
                await asyncio.wait_for(self.db.set_metadata(name, value), timeout=10)
                self._written_state[name] = value
            except Exception as e:
                # Debug only: a database outage already logs elsewhere, and this
                # runs every 30 seconds.
                logger.debug(f"Could not write the listener state: {type(e).__name__}")

    async def _store_message_media(self, message, chat_id: int, media_type: str) -> dict | None:
        """Download a stored message's media and write its row; the live frame's media dict, or None.

        The message row must exist first (the media table's foreign key). Runs
        for a new message and for an edit that replaced the media. Returns the
        nested media dict the viewer's live row uses, or None when nothing was
        written (LISTEN_NEW_MESSAGES_MEDIA off, SKIP_MEDIA, filtered, too large,
        failed, or newer media already stored by another writer).
        """
        if not (self.config.listen_new_messages_media and self.config.should_download_media_for_chat(chat_id)):
            return None
        try:
            download_result = await self._download_media(message, chat_id)
            if not download_result:
                return None
            media_path, media_file_name, content_hash = download_result
            # Create media record (FK to messages now satisfied)
            media_id = f"{chat_id}_{message.id}_{media_type}"
            written = await self.db.insert_media(
                {
                    "id": media_id,
                    "message_id": message.id,
                    "chat_id": chat_id,
                    "type": media_type,
                    "file_path": media_path,
                    "file_name": media_file_name,
                    "content_hash": content_hash,
                    "downloaded": True,
                    "download_date": datetime.utcnow(),
                    # The file's identity: the row is written only where this
                    # file belongs, else it is kept as an earlier media.
                    "telegram_file_id": media_file_id(message.media),
                    "version_date": media_read_date(message),
                    "version_source": "listener",
                }
            )
            if written is None:
                return None
            logger.debug("📎 Downloaded media")
            # Mirror the DB row: insert_media leaves file_size/mime_type/width/
            # height/duration as None in this path (not passed above), so the
            # live row matches what the next poll will return.
            return {
                "id": media_id,
                "type": media_type,
                "file_path": media_path,
                "file_name": media_file_name,
                "file_size": None,
                "mime_type": None,
                "width": None,
                "height": None,
                "duration": None,
            }
        except Exception as e:
            logger.warning(f"Failed to download media for a message: {type(e).__name__}")
            return None

    async def _keep_replaced_media(self, message, chat_id: int) -> str | None:
        """The media type when an edit replaced this message's photo or file, else None.

        Asks ``keep_replaced_media`` with the file id the message carries now.
        When the archived row holds another file, it is kept as a media version
        (with the text it was shown beside) and comes back empty. Runs before
        the edit's text is applied, so both versions carry the date the old
        state began. The new file is fetched by _store_message_media.
        """
        media = getattr(message, "media", None)
        if not media:
            return None
        media_type = self._get_media_type(media)
        telegram_file_id = media_file_id(media)
        if not media_type or telegram_file_id is None:
            return None
        replaced = await self.db.keep_replaced_media(
            chat_id,
            message.id,
            media_type,
            telegram_file_id,
            source="listener",
            edit_date=getattr(message, "edit_date", None),
            edit_hide=message_edit_hide(message),
        )
        return media_type if replaced is True else None

    def _message_media_lock(self, chat_id: int, message_id: int) -> asyncio.Lock:
        """One lock per message for the handlers that write its media.

        Telethon runs handlers concurrently, so an edit can arrive while the
        new-message handler is still downloading the first file, or while an
        earlier edit downloads its own. Without the lock the edit finds no media
        row (or an old one) and the file it brings is never kept. Weak values: a
        lock no handler holds goes away with its last user.
        """
        key = (chat_id, message_id)
        lock = self._media_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._media_locks[key] = lock
        return lock

    def _remember_poll_message(self, poll: dict | None, chat_id: int, message_id: int, topic_id: int | None) -> None:
        """Note which archived message holds a poll, and its forum topic, for the poll updates that name only the poll."""
        poll_id = poll.get("id") if isinstance(poll, dict) else None
        if not isinstance(poll_id, int):
            return
        _, known = self._poll_messages.get(poll_id, (None, []))
        if (chat_id, message_id, topic_id) not in known:
            known = [*known, (chat_id, message_id, topic_id)]
        self._poll_messages[poll_id] = (None, known)
        self._trim_poll_messages()

    def _trim_poll_messages(self) -> None:
        while len(self._poll_messages) > POLL_LOOKUP_CACHE_SIZE:
            self._poll_messages.pop(next(iter(self._poll_messages)))

    async def _archived_poll_messages(self, poll_id: int) -> list[tuple[int, int, int | None]]:
        """The archived (chat_id, message_id, topic id) that hold the poll (``find_poll_messages``), cached."""
        cached = self._poll_messages.get(poll_id)
        now = time.monotonic()
        if cached is not None and (cached[0] is None or cached[0] > now):
            return cached[1]
        found = await self.db.find_poll_messages(poll_id)
        self._poll_messages[poll_id] = (None if found else now + POLL_LOOKUP_MISS_SECONDS, found)
        self._trim_poll_messages()
        return found

    async def _keep_snapshots(self, chat_id: int, message_id: int, observed: dict[str, dict]) -> None:
        """Keep the poll or link-preview state an event shows when it differs from the newest kept."""
        if not observed:
            return
        written = await self.db.record_message_snapshots(chat_id, message_id, observed, source="listener")
        if isinstance(written, list) and written:
            self.stats["snapshots_kept"] += len(written)
            logger.debug("🗳️ Kept a later state (%s)", ", ".join(written))

    def _register_handlers(self) -> None:
        """Register Telethon event handlers."""

        @self.client.on(events.MessageEdited)
        async def on_message_edited(event: events.MessageEdited.Event) -> None:
            """
            Handle message edit events.

            Operations are QUEUED, not applied immediately.
            The background processor applies them after the buffer delay,
            allowing burst detection BEFORE any data is modified.
            """
            self._last_update_at = datetime.now(UTC)
            # Check if edits are enabled
            if not self.config.listen_edits:
                return

            try:
                chat_id = self._get_marked_id(event.chat_id)

                if not self._should_process_chat(chat_id):
                    return

                # Skip edits in excluded forum topics
                message = event.message
                if self.config.should_skip_topic(chat_id, extract_topic_id(message)):
                    return

                self.stats["edits_received"] += 1
                # A Rich Text Editor tree that arrived cut short is completed
                # first; when that fails the edit says its text may be
                # truncated, so a text that is a prefix of the archived one
                # replaces nothing.
                whole = await complete_rich_message(self.client, message)
                new_text = effective_message_text(message)
                edit_date = message.edit_date
                edit_hide = message_edit_hide(message)
                formatting = message_formatting(message)

                # Edits are never rate limited: an edit keeps the earlier text
                # and its formatting as a version, and Telegram sends reaction
                # changes as edit events, which must not use up the deletion
                # budget. Waits for a download of this message's media still
                # running in another handler, so the check below sees its row.
                frame_media = None
                async with self._message_media_lock(chat_id, message.id):
                    # An edit can replace the photo or file. The old media is kept
                    # as a version BEFORE the text moves, so the old media and the
                    # old text carry the same date in the edit history.
                    replaced_media_type = await self._keep_replaced_media(message, chat_id)

                    # Apply the edit immediately; count and broadcast only when the
                    # archive actually changed, so stats stay honest and the viewer
                    # never displays text the archive rejected as stale.
                    outcome = await self.db.update_message_text(
                        chat_id=chat_id,
                        message_id=message.id,
                        new_text=new_text,
                        edit_date=edit_date,
                        text_may_be_truncated=not whole,
                        edit_hide=edit_hide,
                        formatting=formatting,
                        source="listener",
                        media_changed=replaced_media_type is not None,
                    )
                    await note_entities_custom_emoji(self.db, formatting.get("entities"))
                    # The new file, beside the kept one, under the same rules as a
                    # new message's media (SKIP_MEDIA, size, type filters).
                    if replaced_media_type is not None:
                        frame_media = await self._store_message_media(message, chat_id, replaced_media_type)

                # A poll's votes or closing, or a link preview Telegram filled in
                # or changed: kept beside the first capture whatever the text did.
                # A message not archived yet is stored below with both.
                if outcome != "not_found":
                    observed = {}
                    poll_state = extract_media_poll(message.media)
                    if poll_state is not None:
                        observed["poll"] = poll_state
                        self._remember_poll_message(poll_state, chat_id, message.id, extract_topic_id(message))
                    preview_state = extract_webpage_preview(message)
                    if preview_state is not None:
                        observed["preview"] = preview_state
                    await self._keep_snapshots(chat_id, message.id, observed)

                if outcome == "not_found":
                    # The archive has not stored this message yet: the backup has
                    # not reached it, or it arrived while the listener was away.
                    # Dropping the edit would lose the newest text, so store the
                    # message now through the new-message path, with its current
                    # text and edit_date. That path makes its own scope checks
                    # (LISTEN_NEW_MESSAGES included). backfill=True stores it
                    # quietly: the message is not new, and a reaction to an old
                    # message arrives as an edit too.
                    logger.debug("📝 Edit of a message not archived yet, storing it")
                    if not await on_new_message(event, backfill=True):
                        self.stats["edits_skipped"] += 1
                    return
                if outcome != "applied":
                    self.stats["edits_skipped"] += 1
                    logger.debug("📝 Edit skipped (%s)", outcome)
                    return

                self.stats["edits_applied"] += 1
                logger.debug("📝 Edit applied")

                # Notify viewer of the update
                edit_frame = {
                    "chat_id": chat_id,
                    "message_id": message.id,
                    "new_text": new_text,
                    "edit_date": edit_date.isoformat() if edit_date else None,
                    "edit_hide": edit_hide,
                    # The edit may have changed only the formatting.
                    "entities": formatting.get("entities"),
                }
                # The edit replaced the photo or file and the new one was fetched:
                # the frame carries it in the new_message frame's nested shape.
                if frame_media is not None:
                    edit_frame["media"] = {key: frame_media.get(key) for key in _FRAME_MEDIA_KEYS}
                await self._notify_update("edit", _bounded_edit_frame(edit_frame))

            except Exception as e:
                self.stats["errors"] += 1
                logger.error(f"Error processing edit event: {e}", exc_info=True)

        @self.client.on(events.MessageDeleted)
        async def on_message_deleted(event: events.MessageDeleted.Event) -> None:
            """
            Handle message deletion events.

            Rate-limited: if too many deletions occur in a short time,
            further deletions are blocked to protect the backup.
            """
            self._last_update_at = datetime.now(UTC)
            # Check if deletions are enabled (DEFAULT: FALSE; opt-in mirror mode)
            if not self.config.listen_deletions:
                if event.deleted_ids:
                    self.stats["deletions_skipped"] += len(event.deleted_ids)
                    logger.debug(f"⏭️ Deletion skipped (LISTEN_DELETIONS=false): {len(event.deleted_ids)} messages")
                return

            # Ids the rate limiter refused in this event, logged together below.
            blocked_ids: list[int] = []
            try:
                # Note: event.chat_id might be None for some deletion events
                chat_id = event.chat_id
                if chat_id is not None:
                    chat_id = self._get_marked_id(chat_id)

                    if not self._should_process_chat(chat_id):
                        return

                # Process each deletion
                for msg_id in event.deleted_ids:
                    self.stats["deletions_received"] += 1

                    # If chat_id is unknown, resolve it from DB first
                    # Message IDs are only unique within a chat — skip ambiguous cases
                    effective_chat_id = chat_id
                    if effective_chat_id is None:
                        try:
                            resolved = await self.db.get_chat_id_for_message(msg_id)
                            if resolved is None:
                                logger.debug(f"⚠️ Deletion skipped (not found or ambiguous): msg={msg_id}")
                                continue

                            if not self._should_process_chat(resolved):
                                continue

                            # Apply rate limit like the normal path
                            allowed, reason = self._protector.check_operation(resolved, "deletion")
                            if not allowed:
                                self.stats["operations_discarded"] += 1
                                self.stats["deletions_blocked"] += 1
                                blocked_ids.append(msg_id)
                                continue

                            await self._apply_message_deletion(resolved, msg_id)
                            self.stats["deletions_applied"] += 1
                        except Exception as e:
                            self.stats["errors"] += 1
                            logger.warning(f"Could not apply deletion for msg {msg_id}: {e}")
                        continue

                    if not self._should_process_chat(effective_chat_id):
                        continue

                    # Check rate limit before applying
                    allowed, reason = self._protector.check_operation(effective_chat_id, "deletion")

                    if not allowed:
                        self.stats["operations_discarded"] += 1
                        self.stats["deletions_blocked"] += 1
                        blocked_ids.append(msg_id)
                        continue

                    # Apply the deletion immediately
                    await self._apply_message_deletion(effective_chat_id, msg_id)
                    self.stats["deletions_applied"] += 1

            except Exception as e:
                self.stats["errors"] += 1
                logger.error(f"Error processing deletion event: {e}", exc_info=True)
            finally:
                if blocked_ids:
                    self._log_blocked_deletions(blocked_ids)

        @self.client.on(events.NewMessage)
        async def on_new_message(event: events.NewMessage.Event, *, backfill: bool = False) -> bool:
            """
            Handle new messages.

            If LISTEN_NEW_MESSAGES is enabled, saves messages to database in real-time.
            Otherwise, just tracks chat IDs for edits/deletions.

            on_message_edited also calls it, with its MessageEdited event (a
            NewMessage event subclass) and ``backfill=True``, for an edit of a
            message the archive has not stored yet. A back-fill stores the
            message exactly the same way but announces nothing: no NEW_MESSAGE
            notification (so no viewer row or push for an old message) and no
            new_messages_* counts; it counts in edits_stored_as_new instead.

            Returns True when the message row was written (Telethon ignores it;
            the edit handler counts with it).
            """
            self._last_update_at = datetime.now(UTC)
            stored = False
            try:
                chat_id = self._get_marked_id(event.chat_id)

                # Add to tracked chats if we should be backing up this chat
                if chat_id not in self._tracked_chat_ids:
                    if self._should_process_chat(chat_id):
                        self._tracked_chat_ids.add(chat_id)
                        logger.debug(f"Added chat {chat_id} to tracking list")

                # Skip if not in tracked chats
                if not self._should_process_chat(chat_id):
                    return False

                # Save the message to database
                message = event.message

                # Extract topic ID early for filtering and message_data
                # v6.2.0: reply_to_top_id added for forum topic threading
                reply_to_top_id = extract_topic_id(message)

                # Skip messages in excluded forum topics
                if self.config.should_skip_topic(chat_id, reply_to_top_id):
                    logger.debug(f"⏭️ Skipping message in excluded topic {reply_to_top_id}: chat={chat_id}")
                    return False

                if not backfill:
                    self.stats["new_messages_received"] += 1

                # If LISTEN_NEW_MESSAGES is disabled, just track for edits/deletions
                if not self.config.listen_new_messages:
                    return False

                # Ensure chat exists in database (prevents FK violation for new chats)
                chat_entity = await event.get_chat()
                if chat_entity:
                    chat_data = {
                        "id": chat_id,
                        "type": self._get_chat_type(chat_entity),
                        "title": getattr(chat_entity, "title", None),
                        "username": getattr(chat_entity, "username", None),
                        "first_name": getattr(chat_entity, "first_name", None),
                        "last_name": getattr(chat_entity, "last_name", None),
                        "account_deleted": account_deleted(chat_entity),
                    }
                    await self.db.upsert_chat(chat_data)

                # message.sender is usually already attached by Telethon for live
                # NewMessage events; fall back to a single flood-aware get_sender()
                # call only when it's missing, instead of skipping the snapshot.
                sender = message.sender
                if sender is None:
                    try:
                        sender = await call_with_flood_retry(event.get_sender)
                    except Exception:
                        sender = None

                # Save sender information if available
                # sender_user is kept for the WS notify payload below (mirrors the API row's
                # flat first_name/last_name/username fields).
                sender_user = None
                if sender and isinstance(sender, User):
                    user_data = {
                        "id": sender.id,
                        "username": sender.username,
                        "first_name": sender.first_name,
                        "last_name": sender.last_name,
                        "phone": sender.phone,
                        "is_bot": sender.bot,
                        "account_deleted": account_deleted(sender),
                    }
                    await self.db.upsert_user(user_data)
                    sender_user = user_data

                # A long Rich Text Editor message arrives with a partial block
                # tree; the rest of it is fetched here so the row holds the
                # whole text. When the fetch fails the tree stays partial and
                # the row says so, so an archived text that starts with this
                # one stays.
                whole = await complete_rich_message(self.client, message)

                message_data = {
                    "id": message.id,
                    "chat_id": chat_id,
                    "sender_id": message.sender_id,
                    "sender_name": sender_display_name(sender),
                    "date": message.date,
                    "text": message.text or "",
                    "reply_to_msg_id": message.reply_to_msg_id if hasattr(message, "reply_to_msg_id") else None,
                    "reply_to_top_id": reply_to_top_id,
                    "reply_to_text": None,
                    "forward_from_id": None,  # Will be filled by next backup if needed
                    "edit_date": message.edit_date,
                    "edit_hide": message_edit_hide(message),
                    "raw_data": {},
                    "is_outgoing": 1 if message.out else 0,
                    # A tree still cut short: an archived text that starts with this one stays.
                    "text_may_be_truncated": not whole,
                    # The path named on any version this read writes.
                    "version_source": "listener",
                }

                # Formatting, the same contract as the sweep writer: raw_text
                # beside the entities that index into it, a Rich Text Editor
                # message rendered into that contract with its tree kept. An
                # empty list says "no formatting", so a later edit that only
                # adds some is an edit (an absent key reads as unknown).
                formatting = message_formatting(message)
                if "rich_message" in formatting:
                    message_data["text"] = formatting["raw_text"]
                message_data["raw_data"].update(formatting)

                # Capture grouped_id for album detection (multiple photos/videos sent together)
                if message.grouped_id:
                    message_data["raw_data"]["grouped_id"] = str(message.grouped_id)

                # Link-preview cards (#323), same shape as the backfill writer
                # in backup_extraction.py — pure metadata already resolved by
                # Telegram, no extra download or API call needed.
                webpage_preview = extract_webpage_preview(message)
                if webpage_preview:
                    message_data["raw_data"]["webpage"] = webpage_preview

                # Venue, dice, invoice, story, giveaway and the rest of the
                # metadata-only kinds (#401), same shape as the backfill writer:
                # nothing to download, but without this the message arrives with
                # no text and no media and renders as an empty bubble.
                extended_media = extract_extended_media_details(message.media)
                if extended_media is not None:
                    extended_kind, extended_details = extended_media
                    message_data["raw_data"][extended_kind] = extended_details

                # A poll's question, answers and tally, the sweep's first-capture
                # shape; a later poll update that names only the poll finds it.
                poll_state = extract_media_poll(message.media)
                if poll_state is not None:
                    message_data["raw_data"]["poll"] = poll_state
                    self._remember_poll_message(poll_state, chat_id, message.id, reply_to_top_id)

                # v6.0.0: Detect media type for logging (download happens after message insert)
                media_type = None
                if message.media:
                    media_type = self._get_media_type(message.media)

                # Held until the media row is written: an edit of this message
                # arriving meanwhile waits, and then finds the row.
                async with self._message_media_lock(chat_id, message.id):
                    # Insert the message FIRST (required for FK constraint on media table)
                    await self.db.insert_message(message_data)
                    await note_message_custom_emoji(self.db, [message_data])
                    stored = True
                    if backfill:
                        self.stats["edits_stored_as_new"] += 1
                    else:
                        self.stats["new_messages_saved"] += 1

                    # v6.0.0: Handle media - create Media record AFTER message exists
                    # ws_media mirrors the API row's nested media dict for the WS notify payload
                    # below; stays None when media wasn't downloaded/inserted (DB has no record then either).
                    ws_media = await self._store_message_media(message, chat_id, media_type) if media_type else None

                # Send real-time notification (enriched to mirror the API row shape so the
                # viewer can render sender name + media immediately instead of a bare row
                # until the next poll: flat user fields + nested media dict). message_data
                # itself is left untouched since it was already passed to db.insert_message.
                # The truncation flag and the version source are rules for the
                # writer, not row fields. A back-fill announces nothing.
                if self._notifier and not backfill:
                    ws_message = {
                        **{
                            key: value
                            for key, value in message_data.items()
                            if key not in ("text_may_be_truncated", "version_source")
                        },
                        "first_name": sender_user["first_name"] if sender_user else None,
                        "last_name": sender_user["last_name"] if sender_user else None,
                        "username": sender_user["username"] if sender_user else None,
                        "media": ws_media,
                    }
                    await self._notifier.notify(NotificationType.NEW_MESSAGE, chat_id, {"message": ws_message})

                # Log the new message (no text content — avoid leaking message
                # bodies into persistent logs)
                media_indicator = f" [{media_type}]" if media_type else ""
                if backfill:
                    logger.info(f"📩 Message stored from an edit{media_indicator}")
                else:
                    logger.info(f"📩 New message saved: chat={chat_id} msg={message.id}{media_indicator}")

            except Exception as e:
                self.stats["errors"] += 1
                logger.error(f"Error in new message handler: {e}", exc_info=True)
            return stored

        # ChatAction handler - tracks chat metadata changes
        @self.client.on(events.ChatAction)
        async def on_chat_action(event: events.ChatAction.Event) -> None:
            """
            Handle chat action events (photo changes, member joins/leaves, title changes).

            Only active if LISTEN_CHAT_ACTIONS is enabled.
            """
            self._last_update_at = datetime.now(UTC)
            if not self.config.listen_chat_actions:
                return

            try:
                chat_id = self._get_marked_id(event.chat_id)

                if not self._should_process_chat(chat_id):
                    return

                # Track stats
                if "chat_actions" not in self.stats:
                    self.stats["chat_actions"] = 0
                self.stats["chat_actions"] += 1

                action_type = None
                # A chat-photo event always sets ``new_photo``; ``event.photo``
                # then distinguishes a change (a Photo) from a removal (None).
                # The old ``photo is None and not new_photo`` guard matched EVERY
                # non-photo action (joins, title changes, …) and mislabeled them
                # all as photo_removed, since those also carry no photo.
                if event.new_photo and event.photo is not None:
                    action_type = "photo_changed"
                    logger.info(f"📷 Chat photo changed: chat={chat_id}")
                elif event.new_photo and event.photo is None:
                    action_type = "photo_removed"
                    logger.info(f"📷 Chat photo removed: chat={chat_id}")
                elif event.new_title:
                    action_type = "title_changed"
                    logger.info(f"📝 Chat title changed: chat={chat_id}")
                elif event.user_joined:
                    action_type = "user_joined"
                    logger.debug(f"👤 User joined: chat={chat_id}")
                elif event.user_left:
                    action_type = "user_left"
                    logger.debug(f"👤 User left: chat={chat_id}")
                elif event.user_added:
                    action_type = "user_added"
                    logger.debug(f"👤 User added: chat={chat_id}")
                elif event.user_kicked:
                    action_type = "user_kicked"
                    logger.debug(f"👤 User kicked: chat={chat_id}")

                # Save service message for display in viewer
                if action_type:
                    try:
                        # Get actor info if available
                        actor_id = None
                        actor_name = None
                        if hasattr(event, "user_id") and event.user_id:
                            actor_id = event.user_id
                            try:
                                actor = await call_with_flood_retry(self.client.get_entity, event.user_id)
                                actor_name = getattr(actor, "first_name", "") or getattr(actor, "title", "")
                                if hasattr(actor, "last_name") and actor.last_name:
                                    actor_name += f" {actor.last_name}"
                            except:
                                pass

                        # Build service message text
                        service_text = None
                        if action_type == "photo_changed":
                            service_text = (
                                f"{actor_name or 'Someone'} changed the group photo"
                                if actor_name
                                else "Group photo was changed"
                            )
                        elif action_type == "photo_removed":
                            service_text = (
                                f"{actor_name or 'Someone'} removed the group photo"
                                if actor_name
                                else "Group photo was removed"
                            )
                        elif action_type == "title_changed":
                            service_text = f'{actor_name or "Someone"} changed the group name to "{event.new_title}"'
                        elif action_type == "user_joined":
                            service_text = f"{actor_name or 'Someone'} joined the group"
                        elif action_type == "user_left":
                            service_text = f"{actor_name or 'Someone'} left the group"
                        elif action_type == "user_added":
                            service_text = f"{actor_name or 'Someone'} was added to the group"
                        elif action_type == "user_kicked":
                            service_text = f"{actor_name or 'Someone'} was removed from the group"

                        # Persist only when Telegram delivered a real service
                        # message carrying a genuine id and date. Participant-only
                        # syncs have action_message=None; the old code fabricated a
                        # wall-clock-derived id for them, writing ~2 phantom rows
                        # per join/leave that duplicate on reconnect and never
                        # align with the real timeline.
                        service_msg = getattr(event, "action_message", None)
                        service_msg_id = getattr(service_msg, "id", None) if service_msg else None
                        if service_text and service_msg_id:
                            # v6.0.0: media_type removed - service type indicated by raw_data.service_type
                            message_data = {
                                "id": service_msg_id,
                                "chat_id": chat_id,
                                "sender_id": actor_id,
                                "sender_name": actor_name or None,
                                "date": getattr(service_msg, "date", None) or datetime.now(),
                                "text": service_text,
                                "reply_to_msg_id": None,
                                "reply_to_text": None,
                                "forward_from_id": None,
                                "edit_date": None,
                                "raw_data": {
                                    "service_type": "service",
                                    "action_type": action_type,
                                    "new_title": event.new_title if action_type == "title_changed" else None,
                                },
                                "is_outgoing": 0,
                            }
                            await self.db.insert_message(message_data)
                            # service_text may contain a participant's name — keep
                            # the log entry to the numeric chat/action instead
                            logger.info(f"📌 Service message saved: chat={chat_id} action={action_type}")
                    except Exception as e:
                        logger.warning(f"Failed to save service message: {e}")

                # Update chat info if photo or title changed
                if action_type in ("photo_changed", "title_changed"):
                    # Get full entity for update
                    try:
                        entity = await call_with_flood_retry(self.client.get_entity, chat_id)
                        if entity:
                            # Update chat in database
                            chat_data = {
                                "id": chat_id,
                                "type": "channel" if hasattr(entity, "broadcast") else "group",
                                "title": getattr(entity, "title", None),
                                "username": getattr(entity, "username", None),
                                # A fresh entity, so it reports the deletion too.
                                "account_deleted": account_deleted(entity),
                            }
                            await self.db.upsert_chat(chat_data)
                            logger.info(f"✅ Chat {chat_id} metadata updated")

                            # Download new avatar if photo changed
                            if action_type == "photo_changed":
                                await self._download_avatar(entity, chat_id)
                    except Exception as e:
                        logger.warning(f"Failed to update chat metadata for {chat_id}: {e}")

            except Exception as e:
                self.stats["errors"] += 1
                logger.error(f"Error in chat action handler: {e}", exc_info=True)

        # Note: Album handling removed - NewMessage handler captures grouped_id for album grouping
        # The viewer groups messages by grouped_id automatically

        # Pin/Unpin handler - tracks pinned message changes
        @self.client.on(events.Raw(types=[UpdatePinnedMessages, UpdatePinnedChannelMessages]))
        async def on_pinned_messages(event) -> None:
            """
            Handle pin/unpin events for messages.

            This catches when messages are pinned or unpinned in real-time
            and updates the is_pinned field in the database.
            """
            self._last_update_at = datetime.now(UTC)
            try:
                # Get chat ID based on the update type
                if isinstance(event, UpdatePinnedChannelMessages):
                    # For channels: channel_id needs -100 prefix
                    chat_id = -1000000000000 - event.channel_id
                    pinned_messages = event.messages  # List of message IDs that are pinned
                    is_pinning = event.pinned  # True if pinning, False if unpinning
                elif isinstance(event, UpdatePinnedMessages):
                    # For groups/private chats: get peer ID
                    peer = event.peer
                    if hasattr(peer, "user_id"):
                        chat_id = peer.user_id
                    elif hasattr(peer, "chat_id"):
                        chat_id = -peer.chat_id
                    elif hasattr(peer, "channel_id"):
                        chat_id = -1000000000000 - peer.channel_id
                    else:
                        return
                    pinned_messages = event.messages
                    is_pinning = event.pinned
                else:
                    return

                if not self._should_process_chat(chat_id):
                    return

                # Track stats
                if "pins" not in self.stats:
                    self.stats["pins"] = 0
                self.stats["pins"] += len(pinned_messages)

                # Update each message's pinned status
                for msg_id in pinned_messages:
                    await self.db.update_message_pinned(chat_id, msg_id, is_pinning)

                action = "📌 Pinned" if is_pinning else "📌 Unpinned"
                logger.info(f"{action}: chat={chat_id} messages={pinned_messages}")

                # Notify viewer of the update
                await self._notify_update(
                    "pin", {"chat_id": chat_id, "message_ids": pinned_messages, "pinned": is_pinning}
                )

            except Exception as e:
                self.stats["errors"] += 1
                logger.error(f"Error in pin handler: {e}", exc_info=True)

        @self.client.on(events.Raw(types=[UpdateMessagePoll]))
        async def on_message_poll(event) -> None:
            """A poll's votes changed (UpdateMessagePoll), under LISTEN_EDITS.

            The update may carry the results alone. It names only the poll, so
            every archived message holding the poll is a target. Each gets a
            snapshot row when the state differs from the newest kept. A poll's
            closing reaches on_message_edited as well. Never logs ids,
            questions or answers.
            """
            self._last_update_at = datetime.now(UTC)
            if not self.config.listen_edits:
                return
            try:
                poll_id = getattr(event, "poll_id", None)
                state = extract_poll_state(getattr(event, "poll", None), getattr(event, "results", None))
                if state.get("results") is None and "answers" not in state:
                    return
                if not isinstance(poll_id, int):
                    return
                for chat_id, message_id, topic_id in await self._archived_poll_messages(poll_id):
                    # The same scope as an edit: the chat, and the forum topic in SKIP_TOPIC_IDS.
                    if not self._should_process_chat(chat_id) or self.config.should_skip_topic(chat_id, topic_id):
                        continue
                    await self._keep_snapshots(chat_id, message_id, {"poll": state})
            except Exception as e:
                self.stats["errors"] += 1
                logger.error(f"Error in poll update handler: {type(e).__name__}")

    async def run(self) -> None:
        """
        Run the listener until stopped.

        Operations are applied immediately with rate limiting:
        - Normal usage (few deletions) → applied instantly
        - Mass operations → blocked after threshold
        """
        self._running = True
        self.stats["start_time"] = datetime.now()

        # Start the rate limiter
        self._protector.start()

        # Write listener status to database (for viewer to display)
        try:
            await self.db.set_metadata("listener_active_since", datetime.now().isoformat())
            # The blocked-deletion count is per listener start; the heartbeat
            # writes it again only when it changes.
            await self.db.set_metadata("listener_deletions_blocked", "0")
            self._written_state["listener_deletions_blocked"] = "0"
        except Exception as e:
            logger.warning(f"Could not write listener status to DB: {e}")
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(), name="listener_heartbeat")
        self._custom_emoji_task = asyncio.create_task(self._custom_emoji_loop(), name="listener_custom_emoji")

        logger.info("=" * 70)
        logger.info("🎧 Real-time listener started with RATE LIMITING")
        logger.info(f"   Max {self._protector.threshold} ops per {self._protector.window_seconds}s per chat")
        logger.info("   Normal usage works instantly, mass operations blocked")
        logger.info("=" * 70)

        try:
            # Keep running until disconnected or stopped
            await self.client.run_until_disconnected()
        except asyncio.CancelledError:
            logger.info("Listener cancelled")
        finally:
            self._running = False
            if self._heartbeat_task:
                self._heartbeat_task.cancel()
                try:
                    await self._heartbeat_task
                except asyncio.CancelledError:
                    pass
                self._heartbeat_task = None
            if self._custom_emoji_task:
                self._custom_emoji_task.cancel()
                try:
                    await self._custom_emoji_task
                except asyncio.CancelledError:
                    pass
                self._custom_emoji_task = None
            # Keep the counts and the last update of the final seconds. One
            # overall bound, so a database outage at shutdown cannot hold up
            # clearing listener_active_since.
            try:
                await asyncio.wait_for(self._write_listener_state(heartbeat=False), timeout=10)
            except Exception:
                pass
            # Clear listener status when stopped
            try:
                await self.db.set_metadata("listener_active_since", "")
            except Exception:
                pass

            # Stop the processor
            if self._processor_task:
                self._processor_task.cancel()
                try:
                    await self._processor_task
                except asyncio.CancelledError:
                    pass

            # Stop the protector
            await self._protector.stop()

            await self._log_stats()

    async def stop(self) -> None:
        """
        Stop the listener gracefully.

        Only disconnects if we own the client (created it ourselves).
        Shared clients are managed by the connection owner.

        Note: Telethon has a known issue (LonamiWebs/Telethon#782) where internal
        tasks may not be cancelled cleanly, causing asyncio warnings. These are
        harmless and don't affect functionality.
        """
        logger.info("Stopping listener...")
        self._running = False

        # Only disconnect if we own the client
        if self.client and self._owns_client and self.client.is_connected():
            try:
                await self.client.disconnect()
                # Small delay to allow internal task cleanup
                await asyncio.sleep(0.5)
            except Exception as e:
                logger.debug(f"Listener disconnect cleanup: {e}")

        await self._log_stats()
        logger.info("Listener stopped")

    async def _log_stats(self) -> None:
        """Log listener and protection statistics."""
        if self.stats["start_time"]:
            uptime = datetime.now() - self.stats["start_time"]
            protector_stats = self._protector.get_stats()

            logger.info("=" * 70)
            logger.info("📊 Listener Statistics")
            logger.info(f"   Uptime: {uptime}")
            logger.info("")
            logger.info("   📝 Edits:")
            logger.info(f"      Received: {self.stats['edits_received']}")
            logger.info(f"      Applied:  {self.stats['edits_applied']}")
            logger.info(f"      Skipped:  {self.stats['edits_skipped']}")
            logger.info("")
            logger.info("   🗑️ Deletions:")
            logger.info(f"      Received: {self.stats['deletions_received']}")
            logger.info(f"      Applied:  {self.stats['deletions_applied']}")
            if self.stats["deletions_skipped"]:
                logger.info(f"      Skipped (LISTEN_DELETIONS=false): {self.stats['deletions_skipped']}")
            logger.info("")
            logger.info("   📩 New Messages:")
            logger.info(f"      Received: {self.stats['new_messages_received']}")
            logger.info(f"      Saved:    {self.stats['new_messages_saved']}")
            logger.info("")
            logger.info("   🛡️ Protection:")
            logger.info(f"      Rate limits triggered: {protector_stats['rate_limits_triggered']}")
            logger.info(f"      Operations blocked: {protector_stats['operations_blocked']}")
            logger.info(f"      Deletions blocked (not applied): {self.stats['deletions_blocked']}")
            logger.info(f"      Chats rate-limited: {protector_stats['chats_rate_limited']}")

            if self.stats["errors"]:
                logger.warning(f"   ⚠️ Errors: {self.stats['errors']}")

            # Show currently blocked chats
            blocked = self._protector.get_blocked_chats()
            if blocked:
                logger.warning("")
                logger.warning(f"   🚫 Currently blocked chats: {len(blocked)}")
                for chat_id, (reason, discarded) in blocked.items():
                    logger.warning(f"      Chat {chat_id}: {discarded} ops discarded - {reason}")

            logger.info("=" * 70)

    async def close(self) -> None:
        """Clean up resources."""
        await self.stop()
        if self.db:
            await self.db.close()


async def run_listener(config: Config) -> None:
    """
    Run the real-time listener as a standalone process.

    Args:
        config: Configuration object
    """
    listener = await TelegramListener.create(config)

    try:
        await listener.connect()
        await listener.run()
    except KeyboardInterrupt:
        logger.info("Keyboard interrupt received")
    finally:
        await listener.close()


async def main() -> None:
    """Main entry point for standalone listener mode."""
    from .config import Config, setup_logging

    try:
        config = Config()
        setup_logging(config)

        logger.info("=" * 60)
        logger.info("Telegram Archive - Real-time Listener")
        logger.info("=" * 60)
        logger.info("This mode catches message edits and deletions in real-time")
        logger.info("Run alongside the backup scheduler for complete coverage")
        logger.info("=" * 60)

        await run_listener(config)

    except ValueError as e:
        logger.error(f"Configuration error: {e}")
        raise
    except Exception as e:
        logger.error(f"Fatal error: {e}", exc_info=True)
        raise


if __name__ == "__main__":
    asyncio.run(main())
