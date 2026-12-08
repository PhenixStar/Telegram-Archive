"""
Main Telegram backup module.
Handles Telegram client connection, message fetching, and incremental backup logic.
"""

import asyncio
import json
import logging
import os
import random
import time
from datetime import UTC, datetime, timedelta

from telethon import TelegramClient
from telethon.errors import (
    AuthKeyError,
    ChannelPrivateError,
    ChatForbiddenError,
    ChatIdInvalidError,
    FileReferenceExpiredError,
    FloodPremiumWaitError,
    FloodWaitError,
    PeerIdInvalidError,
    RPCError,
    UnauthorizedError,
    UserBannedInChannelError,
    UserDeactivatedError,
)
from telethon.tl.types import (
    Channel,
    Chat,
    InputPeerSelf,
    Message,
    PeerChannel,
    User,
)
from telethon.utils import get_peer_id

from .backup_extraction import BackupExtractionMixin
from .backup_media import BackupMediaMixin
from .config import Config, sync_deletions_edits_older_budget, sync_deletions_edits_window
from .connection import TelegramConnection
from .custom_emoji import (
    collect_stored_custom_emoji,
    fetch_custom_emoji,
    note_entities_custom_emoji,
    note_message_custom_emoji,
)
from .db import DatabaseAdapter, create_adapter
from .folder_utils import (
    FolderChat,
    FolderPeers,
    FolderRules,
    resolve_folder_member_ids,
    resolve_include_folder_chat_ids,
)
from .map_preview import map_point
from .media_errors import is_media_location_error
from .media_integrity import (
    PRESENT,
    RESTORED,
    ShortDownloadError,
    check_complete_download,
    declared_document_size,
    repair_media_row,
    resolve_stored_media_path,
    visible_media_root,
)
from .message_utils import (
    MAP_NOT_SERVED_REASON,
    MAP_PREVIEW_TYPES,
    METADATA_ONLY_MEDIA_TYPES,
    PAYLOAD_BACKFILL_TYPES,
    VCARD_MAX_BYTES,
    broken_shared_link_target,
    contact_payload_from_vcard,
    extract_extended_media_details,
    extract_media_poll,
    extract_webpage_preview,
    is_map_preview_name,
    media_file_id,
    media_read_date,
    message_edit_hide,
    message_formatting,
    message_seen_at,
    payload_has_point,
    place_copy,
    utcnow_naive,
)
from .parallel_download import ParallelDownloader
from .rich_message import effective_message_text, rich_message_of
from .telegram_stall_guard import (
    TELEGRAM_CALL_TIMEOUT_SECONDS,
    iter_with_stall_timeout,
    with_call_timeout,
)

logger = logging.getLogger(__name__)

# A message that fails extraction is retried on later runs, but not forever: after
# this many attempts its record is kept as a permanent marker so a genuinely
# unreadable message stops costing an API call every run.
_MAX_SKIP_ATTEMPTS = 3
# One batched get_messages call per chat per run is enough to recover skips.
_MAX_SKIP_RETRY_BATCH = 100


class TelegramUnreachableError(ConnectionError):
    """Telegram stayed unreachable after a mid-run reconnect attempt."""


def _get_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("Invalid %s=%r, using default=%d", name, raw, default)
        return default


# Flood-wait retry budget (ported from base v7.x for shared use by listener/connection)
MAX_FLOOD_RETRIES = _get_int_env("MAX_FLOOD_RETRIES", 5)
MAX_FLOOD_WAIT_SECONDS = _get_int_env("MAX_FLOOD_WAIT_SECONDS", 3600)


def _get_float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("Invalid %s=%r, using default=%s", name, raw, default)
        return default


# Backoff bounds for the transient media-refresh retry loop (issue #203).
BACKOFF_MIN_SECONDS = _get_float_env("BACKOFF_MIN_SECONDS", 2.0)
BACKOFF_MAX_SECONDS = _get_float_env("BACKOFF_MAX_SECONDS", 300.0)
# backfill-details: ids per get_messages call (Telegram's own cap) and the
# pause between two calls, so a long run stays well under the flood limits.
DETAILS_BACKFILL_BATCH = 100
DETAILS_BACKFILL_PAUSE_SECONDS = 1.0
# backfill-payloads rides on the same batches and pause, and fetches at most
# this many map pictures per run; the rest are counted as deferred.
MAP_PREVIEW_BACKFILL_MAX_PER_RUN = 500
# Bounded re-fetch+retry for transient media errors (expired reference / location
# unavailable). After this many download attempts the item is left for the next
# scheduled backup run instead of being retried indefinitely.
MEDIA_REFRESH_MAX_ATTEMPTS = _get_int_env("MEDIA_REFRESH_MAX_ATTEMPTS", 3)
# Upper bound on a single message-refresh round-trip so it can never hang.
MEDIA_REFRESH_TIMEOUT_SECONDS = _get_int_env("MEDIA_REFRESH_TIMEOUT_SECONDS", 120)


def _media_retry_backoff_seconds(attempt: int) -> float:
    """Bounded exponential backoff (+jitter) between media-refresh retries.

    Location errors are transient server-side conditions, so we pause before
    retrying rather than hammering ``upload.GetFile`` (which risks a FloodWait).
    """
    base = min(BACKOFF_MAX_SECONDS, BACKOFF_MIN_SECONDS * (2.0**attempt))
    return base + random.uniform(0.5, 1.5)


async def call_with_flood_retry(
    coro_fn,
    *args,
    max_retries=MAX_FLOOD_RETRIES,
    call_timeout: float | None = TELEGRAM_CALL_TIMEOUT_SECONDS,
    **kwargs,
):
    """Retry a single async Telegram call on FloodWaitError with bounded sleep.

    Use for one-shot API calls (``get_dialogs``, ``get_entity``, ``get_me``, etc.)
    that are not async iterators. Raises once the retry/wait budget is exceeded.

    Each attempt is bounded by ``call_timeout`` (``TimeoutError`` when exceeded) so
    a request lost to a dead connection cannot hang forever; the FloodWait sleep
    between attempts is not timed. Pass ``call_timeout=None`` for operations with
    their own bound, such as media downloads.
    """
    retries = 0
    while True:
        try:
            return await with_call_timeout(coro_fn(*args, **kwargs), call_timeout)
        except (FloodWaitError, FloodPremiumWaitError) as e:
            retries += 1
            if retries > max_retries:
                logger.error(
                    "FloodWait: exceeded %d retries on %s, giving up",
                    max_retries,
                    getattr(coro_fn, "__name__", coro_fn),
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
                max_retries,
            )
            await asyncio.sleep(wait_seconds + 1)  # +1s buffer to avoid boundary re-trigger


async def iter_messages_with_flood_retry(client, entity, *, min_id=0, **kwargs):
    """Wrap ``client.iter_messages`` so FloodWaitError is logged and retried.

    With ``flood_sleep_threshold=0`` on the client, every flood-wait bubbles up
    as an exception. We log the wait and resume iteration from the last yielded
    message id so progress isn't lost. Bounded by MAX_FLOOD_RETRIES consecutive
    waits-without-progress and MAX_FLOOD_WAIT_SECONDS. FLOOD_WAIT_LOG_THRESHOLD
    (default 10s) suppresses noise for short routine waits. Ascending only.
    """
    if not kwargs.get("reverse", False):
        raise ValueError("iter_messages_with_flood_retry only supports reverse=True (ascending) iteration")
    try:
        log_threshold_seconds = int(os.getenv("FLOOD_WAIT_LOG_THRESHOLD", "10"))
    except (ValueError, TypeError):
        log_threshold_seconds = 10
    resume_from = min_id
    retries = 0
    while True:
        try:
            async for msg in iter_with_stall_timeout(client.iter_messages(entity, min_id=resume_from, **kwargs)):
                yield msg
                if getattr(msg, "id", None) is not None:
                    resume_from = max(resume_from, msg.id)
                retries = 0
            return
        except (FloodWaitError, FloodPremiumWaitError) as e:
            retries += 1
            if retries > MAX_FLOOD_RETRIES:
                logger.error(
                    "FloodWait: exceeded %d retries without progress, giving up (last_msg_id=%s)",
                    MAX_FLOOD_RETRIES,
                    resume_from,
                )
                raise
            if e.seconds > MAX_FLOOD_WAIT_SECONDS:
                logger.error(
                    "FloodWait: required wait %ss exceeds MAX_FLOOD_WAIT_SECONDS=%s; aborting (last_msg_id=%s)",
                    e.seconds,
                    MAX_FLOOD_WAIT_SECONDS,
                    resume_from,
                )
                raise
            wait_seconds = max(0, e.seconds)
            if e.seconds >= log_threshold_seconds:
                logger.warning(
                    "FloodWait: sleeping %ss before resuming (last_msg_id=%s, retry=%d/%d)",
                    wait_seconds,
                    resume_from,
                    retries,
                    MAX_FLOOD_RETRIES,
                )
            await asyncio.sleep(wait_seconds + 1)  # +1s buffer to avoid boundary re-trigger


def _fetched_messages(result) -> list:
    """The messages a ``messages.getRichMessage`` answer carries, or an empty list."""
    messages = getattr(result, "messages", None)
    return list(messages) if isinstance(messages, (list, tuple)) else []


async def complete_rich_message(client, message) -> bool:
    """Swap the whole block tree into a Rich Text Editor message that arrived truncated.

    Telegram ships a long Rich Text Editor message with a partial tree marked
    ``part=True``; ``messages.getRichMessage`` returns all of it. The fetched
    tree replaces ``message.rich_message`` in place, so every writer renders
    the whole text, but only when it is the same message (id), at the same
    edit (``edit_date``), complete, and starts with the text that arrived (the
    date has one-second resolution). Never raises for a Telegram message: on
    any failure the partial tree stays, which still beats none.

    Called directly, not through call_with_flood_retry: the rest of a tree is
    not worth stalling a sweep message or a listener event through FloodWait
    sleeps. A FloodWait pauses the fetch on that client (shared by the backup
    and the listener) for as long as Telegram asked; meanwhile partial trees
    stay partial without a request.

    Returns False only when a partial tree stays partial.
    """
    rich = rich_message_of(message)
    if rich is None or getattr(rich, "part", None) is not True:
        return True
    paused_until = getattr(client, "_ta_rich_message_paused_until", 0.0)
    if isinstance(paused_until, float) and time.monotonic() < paused_until:
        return False  # isinstance: mock clients auto-create attributes
    from telethon.tl.functions.messages import GetRichMessageRequest

    try:
        result = await client(GetRichMessageRequest(peer=message.peer_id, id=message.id))
    except (FloodWaitError, FloodPremiumWaitError) as e:
        # Read again: a request in flight beside this one may have set a longer pause.
        now = time.monotonic()
        paused_until = getattr(client, "_ta_rich_message_paused_until", 0.0)
        paused_until = max(paused_until if isinstance(paused_until, float) else 0.0, now + e.seconds)
        client._ta_rich_message_paused_until = paused_until
        logger.warning(f"Partial rich messages stay partial for {round(paused_until - now)}s after a FloodWait")
        return False
    except Exception as e:
        # Type only: an RPC error can name the peer.
        logger.warning(f"Could not fetch the rest of a partial rich message: {type(e).__name__}")
        return False
    arrived = effective_message_text(message)
    for fetched in _fetched_messages(result):
        whole = rich_message_of(fetched)
        if (
            getattr(fetched, "id", None) == message.id
            and getattr(fetched, "edit_date", None) == getattr(message, "edit_date", None)
            and whole is not None
            and getattr(whole, "part", None) is not True
            and effective_message_text(fetched).startswith(arrived)
        ):
            message.rich_message = whole
            return True
    return False



def _reaction_rows(snapshot: list[dict]) -> list[dict]:
    """A per-emoji snapshot (``emoji``, ``count``, ``user_ids``) as reaction rows.

    One row per reactor Telegram names (count 1) plus one ``user_id`` None row
    for the rest of the count, the shape the ``reactions`` table keeps.
    """
    rows: list[dict] = []
    for reaction in snapshot:
        user_ids = reaction.get("user_ids") or []
        if user_ids:
            for user_id in user_ids:
                rows.append({"emoji": reaction["emoji"], "user_id": user_id, "count": 1})
            remaining = (reaction.get("count") or 0) - len(user_ids)
            if remaining > 0:
                rows.append({"emoji": reaction["emoji"], "user_id": None, "count": remaining})
        else:
            rows.append({"emoji": reaction["emoji"], "user_id": None, "count": reaction.get("count", 1)})
    return rows


def _flag_reaction_snapshot(message, message_data: dict) -> None:
    """Say whether ``message_data["reactions"]`` is a whole, full snapshot.

    Called for messages Telegram returned in a read that carries their
    reactions: the sweep's ``messages.getHistory`` (``iter_messages``) and
    ``messages.getMessages`` reads. There ``reactions`` None means the message
    has no reactions (Telegram leaves the empty field out), so it is a full,
    empty snapshot, as upstream treats it (``extract_reactions(None) == []``
    then reconciles down to zero): ``_reactions_full`` is set and the stored
    reactions are stamped as taken back. Nothing else sets the flag, so a
    message dict built any other way (an update, an import) never takes a
    reaction back with an empty list. A message type without the field at all
    reads no reactions: ``reactions`` becomes None.

    The extraction answers ``[]`` both for a message without reactions and
    when it failed part-way, and a failed one would mark every reaction as
    taken back. Each Telegram result yields one entry, so fewer entries than
    results means it failed: ``reactions`` becomes None and nothing is
    reconciled. A ``min`` payload is partial: flagged ``_reactions_min``, and
    never full.
    """
    message_data["_reactions_full"] = False
    if not hasattr(message, "reactions"):
        message_data["reactions"] = None
        message_data["_reactions_min"] = False
        return
    reactions_obj = message.reactions
    message_data["_reactions_min"] = getattr(reactions_obj, "min", False) is True
    if reactions_obj is None:
        message_data["_reactions_full"] = isinstance(message_data.get("reactions"), list)
        return
    try:
        expected = len(getattr(reactions_obj, "results", None) or [])
    except TypeError:
        message_data["reactions"] = None
        return
    extracted = message_data.get("reactions")
    if not isinstance(extracted, list) or len(extracted) != expected:
        message_data["reactions"] = None
        return
    message_data["_reactions_full"] = not message_data["_reactions_min"]


class TelegramBackup(BackupMediaMixin, BackupExtractionMixin):
    """Main class for managing Telegram backups."""

    def __init__(
        self,
        config: Config,
        db: DatabaseAdapter,
        client: TelegramClient | None = None,
        connection: TelegramConnection | None = None,
    ):
        """
        Initialize Telegram backup manager.

        Args:
            config: Configuration object
            db: Async database adapter (must be initialized before passing)
            client: Optional existing TelegramClient to use (for shared connection).
                   If not provided, will create a new client in connect().
            connection: Optional TelegramConnection wrapping the shared client.
                   When provided, a mid-run connection error triggers
                   ``connection.ensure_connected()`` so the rest of THIS run
                   can heal instead of every remaining item failing until the
                   next scheduled backup cycle reconnects. Purely additive —
                   omitting it (the default) keeps the old skip-and-continue
                   behavior unchanged.
        """
        self.config = config
        self.config.validate_credentials()
        self.db = db
        self.client: TelegramClient | None = client
        self._connection: TelegramConnection | None = connection
        self._owns_client = client is None  # Track if we created the client
        self._cleaned_media_chats: set[int] = set()  # Track chats already cleaned this session
        # Lazily-built parallel downloader (issue #183). Stays None until the
        # first large file when the feature is enabled; disabled for the rest of
        # the run if the client lacks the required Telethon internals.
        self._parallel_downloader: ParallelDownloader | None = None
        self._parallel_download_disabled = False
        # Marked ids of supergroups adopted after a group→supergroup migration
        # (#228). Loaded from the metadata KV at the start of each backup_all run
        # when FOLLOW_CHAT_MIGRATIONS is on; merged into the effective sweep scope.
        self._followed_migration_ids: set[int] = set()

        logger.info("TelegramBackup initialized")

    @classmethod
    async def create(
        cls,
        config: Config,
        client: TelegramClient | None = None,
        connection: TelegramConnection | None = None,
    ) -> "TelegramBackup":
        """
        Factory method to create TelegramBackup with initialized database.

        Args:
            config: Configuration object
            client: Optional existing TelegramClient to use (for shared connection)
            connection: Optional TelegramConnection for mid-run reconnect healing

        Returns:
            Initialized TelegramBackup instance
        """
        db = await create_adapter()
        return cls(config, db, client=client, connection=connection)

    async def connect(self):
        """
        Connect to Telegram and authenticate.

        If a client was provided in __init__, verifies it's connected.
        Otherwise, creates a new client and connects.
        """
        # If using shared client, just verify it's connected
        if self.client is not None and not self._owns_client:
            if not self.client.is_connected():
                raise RuntimeError("Shared client is not connected")
            logger.debug("Using shared Telegram client")
            return

        # Create new client (pass shared kwargs so proxy + flood settings apply,
        # matching listener/setup_auth/restore client creation).
        logger.info(f"Using Telethon session database: {self.config.session_path}.session")
        self.client = TelegramClient(
            self.config.session_path,
            self.config.api_id,
            self.config.api_hash,
            **self.config.get_telegram_client_kwargs(),
        )
        self._owns_client = True

        # Fix for database locked errors: Enable WAL mode for session DB
        # This is critical for concurrency when the viewer is also running
        try:
            if hasattr(self.client.session, "_conn"):
                # Ensure connection is open
                if self.client.session._conn is None:
                    # Trigger connection if lazy loaded (though usually it's open)
                    pass

                if self.client.session._conn:
                    self.client.session._conn.execute("PRAGMA journal_mode=WAL")
                    self.client.session._conn.execute("PRAGMA busy_timeout=30000")
                    logger.info("Enabled WAL mode for Telethon session database")
        except Exception as e:
            logger.warning(f"Could not enable WAL mode for session DB: {e}")

        # Connect without starting interactive flow
        await self.client.connect()

        # Check authorization status
        if not await self.client.is_user_authorized():
            logger.error("❌ Session not authorized!")
            logger.error("Please run the authentication setup first:")
            logger.error("  Docker: ./init_auth.bat (Windows) or ./init_auth.sh (Linux/Mac)")
            logger.error("  Local:  python -m src.setup_auth")
            raise RuntimeError("Session not authorized. Please run authentication setup.")

        await call_with_flood_retry(self.client.get_me)  # confirm the session is authorized
        logger.info("Connected to Telegram")

    async def disconnect(self):
        """
        Disconnect from Telegram.

        Only disconnects if we own the client (created it ourselves).
        Shared clients are managed by the connection owner.
        """
        if self.client and self._owns_client:
            await self.client.disconnect()
            logger.info("Disconnected from Telegram")

    async def _heal_connection(self) -> bool:
        """Best-effort mid-run reconnect via the shared ``TelegramConnection``.

        Telethon stops reconnecting after a connection failure and marks the
        client disconnected; every later request then raises until something
        calls ``connect()`` again. Without a shared connection reference the
        only place that happens is the start of the next scheduled backup
        job, so a network outage mid-run fails every remaining item in THIS
        run. When a ``TelegramConnection`` was passed in, heal it now so the
        run can continue; refresh ``self.client`` from the (possibly new)
        healed client.

        No-ops when no connection was provided (old contract) — callers keep
        their existing skip-and-continue behavior, unchanged from before.

        Returns ``False`` only when a reconnect was attempted and failed.
        """
        if self._connection is None:
            return True
        try:
            await self._connection.ensure_connected()
            healed = self._connection.client
            if healed is not self.client:
                # The parallel downloader keeps the client it was built with;
                # drop it so the next large file builds one on the new client.
                self._parallel_downloader = None
            self.client = healed
            return True
        except Exception as e:
            logger.warning(f"Mid-run reconnect attempt failed: {e}")
            return False

    async def _heal_or_end_run(self) -> None:
        """Heal the connection, or end the run when Telegram is unreachable.

        While the network is down every remaining chat or gap fails the same way,
        and each attempt waits out Telethon's full reconnect cycle (about two
        minutes), so grinding on only stretches one outage across hours. The
        cursor is checkpointed per batch, so the next scheduled run resumes.
        """
        if not await self._heal_connection():
            raise TelegramUnreachableError("Telegram unreachable after a reconnect attempt; ending this run early")

    async def _load_followed_migrations(self) -> None:
        """Load adopted-supergroup ids from the metadata KV (#228).

        Populates ``self._followed_migration_ids`` from the ``followed_migrations``
        metadata key (a JSON list of marked ids). Only consulted when
        FOLLOW_CHAT_MIGRATIONS is on; when off the set stays empty so nothing is
        treated as followed and the sweep only warns. Never raises — a missing or
        malformed value degrades to "nothing followed yet".
        """
        self._followed_migration_ids = set()
        if not self.config.follow_chat_migrations:
            return
        try:
            raw = await self.db.get_metadata("followed_migrations")
        except Exception as e:
            logger.warning("Could not load followed migrations: %s", type(e).__name__)
            return
        if not raw:
            return
        try:
            loaded = json.loads(raw)
        except (ValueError, TypeError):
            logger.warning("Malformed followed_migrations metadata; ignoring")
            return
        if isinstance(loaded, list):
            self._followed_migration_ids = {x for x in loaded if isinstance(x, int)}

    def _is_followed_migration(self, chat_id: int) -> bool:
        """True if ``chat_id`` was adopted via FOLLOW_CHAT_MIGRATIONS (#228)."""
        return self.config.follow_chat_migrations and chat_id in self._followed_migration_ids

    async def _reconcile_migrations(self, dialogs: list, backed_up_chat_ids: set[int]) -> None:
        """Detect group→supergroup migrations and warn or follow them (#228).

        Migration is invisible to the live handlers (Telethon surfaces the
        ``MessageActionChatMigrateTo``/``ChannelMigrateFrom`` service message to
        neither NewMessage nor ChatAction), so the scheduled sweep is the only
        sound detection point. Two sources are combined:

        * PRIMARY — the migrated basic group's ``Chat`` entity is still returned
          in the dialog list and carries ``.migrated_to`` (an InputChannel).
        * SECONDARY — a stored ``chat_migrate_to`` service marker, which covers
          migrations that happened while the archiver was offline (the dead
          basic group may no longer surface as a dialog).

        For each new supergroup id NOT already captured this run / configured /
        followed: when FOLLOW_CHAT_MIGRATIONS is on it is adopted (persisted to
        the metadata KV and backed up immediately this run); otherwise a
        count-only warning fires — re-emitted every run until acted on, so the
        silent capture-stop can never go unnoticed. PII: counts only, never ids.
        """
        try:
            migrations: dict[int, int] = {}

            # PRIMARY: entities the sweep already fetched this run.
            for dialog in dialogs:
                entity = getattr(dialog, "entity", None)
                migrated_to = getattr(entity, "migrated_to", None)
                channel_id = getattr(migrated_to, "channel_id", None) if migrated_to is not None else None
                if channel_id is None:
                    continue
                old_id = self._get_marked_id(entity)
                migrations[old_id] = get_peer_id(PeerChannel(channel_id))

            # SECONDARY: stored markers (migrations that happened while offline).
            try:
                for old_id, new_id in await self.db.get_migration_markers():
                    migrations.setdefault(old_id, new_id)
            except Exception as e:
                logger.warning("Migration marker lookup failed: %s", type(e).__name__)

            if not migrations:
                return

            # Ids the user already arranged to capture (explicit config) or
            # explicitly opted out of (exclude lists take priority — no nag).
            configured = (
                self.config.chat_ids
                | self.config.global_include_ids
                | self.config.groups_include_ids
                | self.config.channels_include_ids
            )
            excluded = (
                self.config.global_exclude_ids | self.config.groups_exclude_ids | self.config.channels_exclude_ids
            )

            out_of_scope: set[int] = set()
            for new_id in migrations.values():
                if new_id in excluded:
                    continue  # user opted the new supergroup out
                if new_id in backed_up_chat_ids or new_id in configured:
                    continue  # already in scope and captured
                # A migrated supergroup is always a megagroup, so ask the
                # type-based filter directly: in all-groups mode (no include
                # list) the new supergroup is naturally in scope and will be
                # captured on its own, so warning about it would be spurious.
                if self.config.should_backup_chat(new_id, is_user=False, is_group=True, is_channel=False, is_bot=False):
                    continue
                if self.config.follow_chat_migrations and new_id in self._followed_migration_ids:
                    continue  # already adopted on a previous run
                out_of_scope.add(new_id)

            if not out_of_scope:
                return

            if self.config.follow_chat_migrations:
                # Adopt: persist first (durable), then capture this run.
                self._followed_migration_ids |= out_of_scope
                try:
                    await self.db.set_metadata("followed_migrations", json.dumps(sorted(self._followed_migration_ids)))
                except Exception as e:
                    logger.warning("Could not persist followed migrations: %s", type(e).__name__)
                captured = 0
                for new_id in out_of_scope:
                    try:
                        if await self._backup_followed_migration(new_id):
                            backed_up_chat_ids.add(new_id)
                            captured += 1
                    except Exception as e:
                        logger.warning("Could not capture a newly-followed supergroup: %s", type(e).__name__)
                logger.info(
                    "FOLLOW_CHAT_MIGRATIONS: adopted %d migrated supergroup(s), captured %d this run",
                    len(out_of_scope),
                    captured,
                )
            else:
                logger.warning(
                    "%d tracked group(s) migrated to a supergroup not in scope; capture stops for them "
                    "until you add the new id to GROUPS_INCLUDE_CHAT_IDS or enable FOLLOW_CHAT_MIGRATIONS",
                    len(out_of_scope),
                )
        except Exception as e:
            logger.warning("Migration reconciliation failed: %s", type(e).__name__)

    async def _backup_followed_migration(self, new_id: int) -> bool:
        """Fetch and back up a newly-adopted supergroup this run (#228).

        Returns True when the supergroup was fetched and backed up, False when it
        is inaccessible (caught and count-only-logged so the sweep never crashes).
        """
        try:
            entity = await call_with_flood_retry(self.client.get_entity, new_id)
        except Exception as e:
            logger.warning("Followed supergroup is inaccessible this run: %s", type(e).__name__)
            return False

        class _FollowedDialog:
            def __init__(self, followed_entity):
                self.entity = followed_entity
                self.date = datetime.now()

        await self._backup_dialog(_FollowedDialog(entity), is_archived=False)
        return True

    async def backup_all(self):
        """
        Perform backup of all configured chats.
        This is the main entry point for scheduled backups.
        """
        try:
            logger.info("Starting backup process...")

            # Connect to Telegram
            logger.info("Connecting to Telegram...")
            await self.client.start(phone=self.config.phone)

            # Get current user info
            me = await call_with_flood_retry(self.client.get_me)
            logger.info("Logged in")

            # Store owner ID and backfill is_outgoing for existing messages
            await self.db.set_metadata("owner_id", str(me.id))
            await self.db.backfill_is_outgoing(me.id)

            # Refresh *_INCLUDE_FOLDER_IDS membership before the dialog
            # filtering pass below reads it. No-op (no extra API call) when
            # the feature is unused or CHAT_IDS whitelist mode is active.
            await self._sync_folder_include_filters(me.id)

            start_time = datetime.now()

            # Store last backup time in UTC at the START of backup (not when it finishes)
            last_backup_time = datetime.utcnow().isoformat() + "Z"
            await self.db.set_metadata("last_backup_time", last_backup_time)

            # Mark a backup as in progress so the viewer can show a "backing up"
            # indicator and treat partial stats as expected (issue #200). Cleared
            # in the finally block below, even if the backup raises.
            await self.db.set_metadata("backup_in_progress", "1")

            # Load the set of supergroups we already adopted after a group→
            # supergroup migration (#228) so they are treated as in-scope this
            # run. Only when FOLLOW_CHAT_MIGRATIONS is on — when off nothing is
            # ever persisted and this stays empty (warning-only behaviour).
            await self._load_followed_migrations()

            await self._normalize_filter_ids()
            await self._reconcile_media_skip_reasons()

            # Get all dialogs (chats)
            logger.info("Fetching dialog list...")
            dialogs = await self._get_dialogs()
            logger.info(f"Found {len(dialogs)} total dialogs")

            # v6.2.0: Fetch archived dialogs
            logger.info("Fetching archived dialogs...")
            archived_dialogs = await self._get_dialogs(archived=True)
            logger.info(f"Found {len(archived_dialogs)} archived dialogs")

            # Build set of archived chat IDs for fast lookup.
            # Only trust this for chats NOT found in the regular dialog list,
            # since Telegram's API may occasionally return a chat in both lists.
            archived_chat_ids = set()
            for dialog in archived_dialogs:
                archived_chat_ids.add(self._get_marked_id(dialog.entity))
            logger.info(
                f"Archived chat IDs from Telegram: {archived_chat_ids & (self.config.global_include_ids | self.config.private_include_ids | self.config.groups_include_ids | self.config.channels_include_ids) if archived_chat_ids else 'none matching includes'}"
            )

            # Filter dialogs based on chat type and ID filters
            # Also delete explicitly excluded chats from database
            filtered_dialogs = []
            explicitly_excluded_chat_ids = set()
            seen_chat_ids = set()  # Track which IDs we've processed from dialogs

            for dialog in dialogs:
                entity = dialog.entity
                # Use marked ID (with -100 prefix for channels/supergroups) to match user config
                chat_id = self._get_marked_id(entity)
                seen_chat_ids.add(chat_id)

                is_bot = isinstance(entity, User) and entity.bot
                is_user = isinstance(entity, User) and not entity.bot
                is_group = isinstance(entity, Chat) or (isinstance(entity, Channel) and entity.megagroup)
                is_channel = isinstance(entity, Channel) and not entity.megagroup

                # Skip channels where user is NOT admin/creator (broadcast channels only)
                # Groups (megagroups) are always backed up regardless of admin status
                if is_channel and not getattr(entity, "creator", False) and not getattr(entity, "admin_rights", None):
                    continue

                # Check if chat is explicitly in an exclude list (not just filtered out)
                is_explicitly_excluded = (
                    chat_id in self.config.global_exclude_ids
                    or ((is_user or is_bot) and chat_id in self.config.private_exclude_ids)
                    or (is_group and chat_id in self.config.groups_exclude_ids)
                    or (is_channel and chat_id in self.config.channels_exclude_ids)
                )

                if is_explicitly_excluded:
                    # Chat is explicitly excluded - mark for deletion
                    explicitly_excluded_chat_ids.add(chat_id)
                elif self.config.should_backup_chat(chat_id, is_user, is_group, is_channel, is_bot):
                    # Chat should be backed up
                    filtered_dialogs.append(dialog)
                elif self._is_followed_migration(chat_id):
                    # Adopted after a group→supergroup migration (#228): in
                    # scope even though it is not in any user include list.
                    filtered_dialogs.append(dialog)

            # Fetch explicitly included chats that weren't in dialogs
            # This handles cases where chats don't appear in the dialog list
            # (newly created, archived, or not recently messaged)
            all_include_ids = (
                self.config.global_include_ids
                | self.config.private_include_ids
                | self.config.groups_include_ids
                | self.config.channels_include_ids
            )
            # Followed migrations (#228) are fetched explicitly too, so an
            # adopted supergroup that no longer surfaces in the dialog list
            # (e.g. not recently active) is still captured.
            missing_include_ids = (
                (all_include_ids | self._followed_migration_ids) - seen_chat_ids - explicitly_excluded_chat_ids
            )

            if missing_include_ids:
                logger.info(
                    f"Fetching {len(missing_include_ids)} explicitly included chats not in regular dialogs: {missing_include_ids}"
                )
                for include_id in missing_include_ids:
                    is_in_archive = include_id in archived_chat_ids
                    try:
                        entity = await call_with_flood_retry(self.client.get_entity, include_id)

                        # Create a simple dialog-like wrapper
                        class SimpleDialog:
                            def __init__(self, entity):
                                self.entity = entity
                                self.date = datetime.now()
                                # A fetched-not-in-dialog-list chat has no "last
                                # dialog message"; the smart-skip check below reads
                                # ``dialog.message`` unconditionally, so expose it
                                # (as None) to avoid an AttributeError crash.
                                self.message = None

                        filtered_dialogs.append(SimpleDialog(entity))
                        logger.info(
                            f"  → Added: chat {include_id}{' [in archive]' if is_in_archive else ' [not in any dialog list]'}"
                        )
                    except Exception as e:
                        logger.warning(f"  → Could not fetch included chat {include_id}: {e}")

            await self._handle_excluded_chats(explicitly_excluded_chat_ids)

            logger.info(f"Backing up {len(filtered_dialogs)} dialogs after filtering")

            if not filtered_dialogs:
                logger.info("No dialogs to back up after filtering")
                return

            # Sort dialogs: priority chats first, then by most recently active
            # Priority chats (PRIORITY_CHAT_IDS) are always processed first
            # Use .timestamp() to avoid comparing timezone-aware vs naive datetimes
            # (Saved Messages chat has UTC timezone, others may be naive)
            # Fixes: https://github.com/GeiserX/Telegram-Archive/issues/12
            priority_ids = self.config.priority_chat_ids

            def dialog_sort_key(d):
                chat_id = self._get_marked_id(d.entity)
                is_priority = chat_id in priority_ids
                timestamp = (getattr(d, "date", None) or datetime.min.replace(tzinfo=UTC)).timestamp()
                # Sort by: (not is_priority, -timestamp) so priority=True sorts first, then by recency
                return (not is_priority, -timestamp)

            filtered_dialogs.sort(key=dialog_sort_key)

            # Log priority chats if any
            if priority_ids:
                priority_count = sum(1 for d in filtered_dialogs if self._get_marked_id(d.entity) in priority_ids)
                if priority_count > 0:
                    logger.info(f"📌 {priority_count} priority chat(s) will be processed first")

            # Bulk-load sync status for smart skip (Phase 1)
            sync_map = await self.db.get_all_last_message_ids()
            has_synced_before = any(v > 0 for v in sync_map.values())

            # Backup each dialog
            # v6.2.0: Check archived_chat_ids so chats in both INCLUDE_CHAT_IDS
            # and the archived folder get the correct is_archived flag immediately.
            # A chat found in the regular dialog list (seen_chat_ids) is NEVER
            # archived, even if Telegram's API also returns it in folder=1.
            total_messages = 0
            backed_up_chat_ids = set()
            # Dialogs the loop below reached; the ones an early stop never
            # reached may still take part in the older-message rotation.
            reached_chat_ids: set[int] = set()
            skipped_chats = 0
            consecutive_empty = 0
            early_stop_threshold = self.config.early_stop_threshold

            for i, dialog in enumerate(filtered_dialogs, 1):
                entity = dialog.entity
                chat_id = self._get_marked_id(entity)
                reached_chat_ids.add(chat_id)
                chat_name = self._get_chat_name(entity)
                is_archived = chat_id in archived_chat_ids and chat_id not in seen_chat_ids
                if chat_id in archived_chat_ids and chat_id in seen_chat_ids:
                    logger.warning(
                        f"  Chat {chat_id} appears in both regular and archived dialog lists - treating as NOT archived"
                    )

                # Phase 1: Smart skip — compare dialog's top message with last synced ID
                last_synced = sync_map.get(chat_id, 0)
                dialog_top_id = dialog.message.id if dialog.message else 0

                if has_synced_before and last_synced > 0 and dialog_top_id <= last_synced:
                    # No new messages — update metadata only
                    chat_data = self._extract_chat_data(entity, is_archived=is_archived)
                    await self.db.upsert_chat(chat_data)
                    backed_up_chat_ids.add(chat_id)
                    skipped_chats += 1
                    consecutive_empty += 1

                    # Phase 2: Early termination after N consecutive empty chats
                    if (early_stop_threshold > 0
                            and consecutive_empty >= early_stop_threshold
                            and i > 10):
                        logger.info(
                            f"Early stop at chat {i}/{len(filtered_dialogs)}: "
                            f"{consecutive_empty} consecutive chats with no new messages"
                        )
                        break
                    continue

                label = f"[{i}/{len(filtered_dialogs)}] Backing up{' (archived)' if is_archived else ''}: chat {chat_id}"
                logger.info(label)

                try:
                    message_count = await self._backup_dialog(dialog, is_archived=is_archived)
                    total_messages += message_count
                    backed_up_chat_ids.add(chat_id)
                    logger.info(f"  → Backed up {message_count} new messages")

                    if message_count == 0:
                        consecutive_empty += 1
                        # Phase 2: Early termination also for full-scanned empty chats
                        if (has_synced_before
                                and early_stop_threshold > 0
                                and consecutive_empty >= early_stop_threshold
                                and i > 10):
                            logger.info(
                                f"Early stop at chat {i}/{len(filtered_dialogs)}: "
                                f"{consecutive_empty} consecutive chats with no new messages"
                            )
                            break
                    else:
                        consecutive_empty = 0

                except (ChannelPrivateError, ChatForbiddenError, UserBannedInChannelError) as e:
                    logger.warning(f"  → Skipped (no access): {e.__class__.__name__}")
                except (TimeoutError, RPCError, ConnectionError, OSError) as e:
                    logger.error(f"  → Connection error backing up chat {chat_id}: {e.__class__.__name__}")
                    await self._heal_or_end_run()
                except Exception as e:
                    logger.error(f"  → Error backing up chat {chat_id}: {e}", exc_info=True)

            if skipped_chats:
                logger.info(f"Smart skip: {skipped_chats} chats had no new messages (metadata updated)")

            # v6.2.0: Backup archived dialogs that weren't already processed above.
            # Apply the same chat type/ID filters so we don't back up unintended chats.
            archived_to_backup = []
            for dialog in archived_dialogs:
                entity = dialog.entity
                chat_id = self._get_marked_id(entity)
                if chat_id in backed_up_chat_ids:
                    continue  # Already backed up with correct is_archived flag
                if chat_id in explicitly_excluded_chat_ids:
                    continue

                is_bot = isinstance(entity, User) and entity.bot
                is_user = isinstance(entity, User) and not entity.bot
                is_group = isinstance(entity, Chat) or (isinstance(entity, Channel) and entity.megagroup)
                is_channel = isinstance(entity, Channel) and not entity.megagroup

                # Skip channels where user is NOT admin/creator
                if is_channel and not getattr(entity, "creator", False) and not getattr(entity, "admin_rights", None):
                    continue

                if self.config.should_backup_chat(
                    chat_id, is_user, is_group, is_channel, is_bot
                ) or self._is_followed_migration(chat_id):
                    archived_to_backup.append(dialog)

            if archived_to_backup:
                logger.info(f"Backing up {len(archived_to_backup)} additional archived dialogs...")
                for i, dialog in enumerate(archived_to_backup, 1):
                    entity = dialog.entity
                    chat_id = self._get_marked_id(entity)
                    reached_chat_ids.add(chat_id)
                    chat_name = self._get_chat_name(entity)
                    logger.info(f"  [Archived {i}/{len(archived_to_backup)}] chat {chat_id}")

                    try:
                        message_count = await self._backup_dialog(dialog, is_archived=True)
                        total_messages += message_count
                        backed_up_chat_ids.add(chat_id)
                        if message_count > 0:
                            logger.info(f"    → Backed up {message_count} new messages")
                    except (ChannelPrivateError, ChatForbiddenError, UserBannedInChannelError) as e:
                        logger.warning(f"    → Skipped (no access): {e.__class__.__name__}")
                    except (TimeoutError, RPCError, ConnectionError, OSError) as e:
                        logger.error(f"    → Connection error: {e}")
                        await self._heal_or_end_run()
                    except Exception as e:
                        logger.error(f"    → Error: {e}", exc_info=True)
            else:
                logger.info("No additional archived dialogs to back up")

            # Rotating full deletion and edit pass over older messages
            # (SYNC_DELETIONS_EDITS_OLDER_PER_RUN). Its progress is saved per
            # batch, and a failure here must never cost the run its folders/stats.
            if sync_deletions_edits_older_budget(self.config) > 0:
                rotation_entities = self._older_rotation_entities(
                    list(filtered_dialogs) + list(archived_to_backup), backed_up_chat_ids, reached_chat_ids, sync_map
                )
                try:
                    await self._rotate_full_sync(rotation_entities)
                except Exception as e:
                    logger.error(f"Older-message rotation failed (resumes next run): {e.__class__.__name__}: {e}")

            # Reconcile group→supergroup migrations (#228): warn (count-only)
            # about tracked groups that migrated out of scope, and — when
            # FOLLOW_CHAT_MIGRATIONS is on — adopt + capture the new supergroup.
            # Guarded internally so it can never abort folders/stats below.
            await self._reconcile_migrations(list(filtered_dialogs) + list(archived_to_backup), backed_up_chat_ids)

            # v6.2.0: Backup forum topics for forum-enabled chats.
            # Idempotent backstop to the early per-dialog fetch in _backup_dialog
            # (issue #200): re-runs after messages exist so the message-inference
            # fallback can fill in any topics the API path missed.
            logger.info("Checking for forum topics...")
            all_backed_up_dialogs = list(filtered_dialogs) + list(archived_to_backup)
            for dialog in all_backed_up_dialogs:
                entity = dialog.entity
                if isinstance(entity, Channel) and getattr(entity, "forum", False):
                    chat_id = self._get_marked_id(entity)
                    try:
                        await self._backup_forum_topics(chat_id, entity)
                    except Exception as e:
                        # Don't let a topic-fetch failure abort folders/stats below.
                        logger.warning(f"End-of-run forum-topic fetch failed (will retry next run): {e}")

            # v6.2.0: Backup user's chat folders
            logger.info("Backing up chat folders...")
            await self._backup_folders()

            # The pictures of custom emoji seen in reactions and text. Always
            # fetched, like profile photos, so DOWNLOAD_MEDIA does not gate them.
            await self._fetch_custom_emoji()

            # Calculate and cache statistics (also updates metadata for the viewer)
            duration = (datetime.now() - start_time).total_seconds()
            stats = await self.db.calculate_and_store_statistics(storage_path=self.config.backup_path)

            # Note: last_backup_time is stored at the START of backup (see beginning of backup_all)

            logger.info("=" * 60)
            logger.info("Backup completed successfully!")
            logger.info(f"Duration: {duration:.2f} seconds")
            logger.info(f"New messages: {total_messages}")
            logger.info(f"Total chats: {stats['chats']}")
            logger.info(f"Total messages: {stats['messages']}")
            logger.info(f"Total media files: {stats['media_files']}")
            logger.info(f"Total storage: {stats['total_size_mb']} MB")
            logger.info("=" * 60)

            # Run media verification if enabled
            if self.config.verify_media:
                await self._verify_and_redownload_media()

        except Exception as e:
            logger.error(f"Backup failed: {e}", exc_info=True)
            raise
        finally:
            # Always clear the in-progress flag, even on failure, so the viewer
            # doesn't show a stuck "backing up" indicator after a crash (#200).
            try:
                await self.db.set_metadata("backup_in_progress", "0")
            except Exception as e:
                logger.warning(f"Failed to clear backup_in_progress flag: {e}")

    async def _get_dialogs(self, archived: bool = False) -> list:
        """
        Get all dialogs (chats) from Telegram.

        Args:
            archived: If True, fetch archived dialogs (folder=1)

        Returns:
            List of dialog objects

        Note: folder=0 explicitly fetches non-archived dialogs only.
        Without folder parameter, Telethon returns ALL dialogs including
        archived ones, which causes overlap with the folder=1 results.
        """
        if archived:
            dialogs = await call_with_flood_retry(self.client.get_dialogs, folder=1)
        else:
            dialogs = await call_with_flood_retry(self.client.get_dialogs, folder=0)
        return dialogs

    async def _refresh_message_for_media(self, chat_id: int, message: Message) -> Message | None:
        """Best-effort re-fetch so Telegram issues an updated media reference/location.

        Bounded by ``MEDIA_REFRESH_TIMEOUT_SECONDS`` so it can never hang, and
        swallows transient errors (returning ``None``) so a failed refresh never
        blows up the surrounding retry loop. Handles a deleted/unavailable
        message (``[]`` or ``[None]``) by returning ``None``.
        """

        async def _get_messages_once():
            # Time only the single Telegram call, so call_with_flood_retry still
            # owns (and is never cancelled mid-) any FloodWait sleep.
            return await asyncio.wait_for(
                self.client.get_messages(chat_id, ids=[message.id]),
                timeout=MEDIA_REFRESH_TIMEOUT_SECONDS,
            )

        try:
            fresh_messages = await call_with_flood_retry(_get_messages_once)
        except (TimeoutError, RPCError, ConnectionError, OSError) as e:
            logger.debug("Could not refresh media reference (%s)", type(e).__name__)
            await self._heal_connection()
            return None
        if fresh_messages and fresh_messages[0]:
            return fresh_messages[0]
        return None

    async def _fetch_media_bytes_bounded(self, message: Message, tmp_path: str, file_size: int, timeout_val):
        """``_fetch_media_bytes`` bounded by a per-operation timeout.

        Timing only the single download operation (rather than the whole
        ``call_with_flood_retry`` wrapper) ensures a Telegram FloodWait sleep is
        never cancelled by the download timeout. A timed-out operation raises
        ``TimeoutError``, which the outer loop in ``_download_media_to_path``
        handles.
        """
        coro = self._fetch_media_bytes(message, tmp_path, file_size)
        if timeout_val is None:
            return await coro
        return await asyncio.wait_for(coro, timeout=timeout_val)

    async def _download_media_to_path(self, message: Message, tmp_path: str, file_size: int, chat_id: int):
        """Download a message's media to ``tmp_path`` with bounded refresh + retry.

        Transient Telegram errors that a fresh message can fix — an expired file
        reference, or an unavailable/invalid media *location* — trigger a
        re-fetch of the message (for a new reference/location). A location error
        is a transient server-side condition, so we also pause with exponential
        backoff before retrying; an expired reference is fixed by the refresh
        itself and is retried immediately. After ``MEDIA_REFRESH_MAX_ATTEMPTS``
        the last real error is raised so the caller records the item as
        not-downloaded; the next scheduled backup run re-attempts it.

        Non-FloodWait errors propagate straight out of ``call_with_flood_retry``
        (which only retries FloodWait), so this loop sees them directly.

        A download shorter than the size Telegram declares
        (``declared_document_size``) is not a finished file: single-stream
        Telethon stops at the first short answer without comparing the total.
        The short file is removed and the download tried again; after the last
        attempt ``ShortDownloadError`` is raised like any other failure, so the
        caller records the item as not downloaded. The parallel path already
        tiles the declared size exactly, so this check costs it nothing.

        Returns the downloaded path on success.
        """
        timeout = getattr(self.config, "download_timeout_seconds", 3600)
        timeout_val = timeout if isinstance(timeout, int) and timeout > 0 else None
        last = MEDIA_REFRESH_MAX_ATTEMPTS - 1
        try:
            for attempt in range(MEDIA_REFRESH_MAX_ATTEMPTS):
                # Start each attempt clean so a prior partial never corrupts it.
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
                try:
                    landed = await call_with_flood_retry(
                        self._fetch_media_bytes_bounded,
                        message,
                        tmp_path,
                        file_size,
                        timeout_val,
                        call_timeout=None,  # bounded by DOWNLOAD_TIMEOUT_SECONDS instead
                    )
                    # Telethon may write under another name than tmp_path (an
                    # appended extension): the file it reports is the one checked
                    # and, when short, removed.
                    check_complete_download(
                        landed if isinstance(landed, str) and landed else tmp_path,
                        declared_document_size(message),
                    )
                    return landed
                except ShortDownloadError as e:
                    if attempt >= last:
                        logger.warning(
                            "Media download stopped early on all %d attempt(s) (%s); leaving it for a future backup run",
                            attempt + 1,
                            e,
                        )
                        raise
                    logger.warning(
                        "Media download stopped early (%s, attempt %d/%d); retrying",
                        e,
                        attempt + 1,
                        MEDIA_REFRESH_MAX_ATTEMPTS,
                    )
                except (FileReferenceExpiredError, RPCError) as e:
                    is_expired_ref = isinstance(e, FileReferenceExpiredError)
                    if not is_expired_ref and not is_media_location_error(e):
                        raise  # not refreshable — let the outer handler record it
                    if attempt >= last:
                        logger.warning(
                            "Media still unavailable after %d attempt(s) (%s); leaving it for a future backup run",
                            attempt + 1,
                            type(e).__name__,
                        )
                        raise
                    refreshed = await self._refresh_message_for_media(chat_id, message)
                    if refreshed is not None:
                        message = refreshed
                        logger.info(
                            "Refreshed media reference after a transient error (attempt %d/%d); retrying",
                            attempt + 1,
                            MEDIA_REFRESH_MAX_ATTEMPTS,
                        )
                    else:
                        logger.info(
                            "Could not refresh media reference (attempt %d/%d); retrying anyway",
                            attempt + 1,
                            MEDIA_REFRESH_MAX_ATTEMPTS,
                        )
                    if not is_expired_ref:
                        await asyncio.sleep(_media_retry_backoff_seconds(attempt))
                except TimeoutError:
                    if attempt >= last:
                        logger.error(
                            "Media download timed out after %ss on attempt %d/%d; giving up for this run",
                            timeout,
                            attempt + 1,
                            MEDIA_REFRESH_MAX_ATTEMPTS,
                        )
                        raise
                    logger.warning(
                        "Media download timed out after %ss (attempt %d/%d); retrying",
                        timeout,
                        attempt + 1,
                        MEDIA_REFRESH_MAX_ATTEMPTS,
                    )
                except (ConnectionError, OSError) as e:
                    # Mid-run network drop: heal the shared connection (if any)
                    # before retrying, otherwise every remaining attempt/item
                    # would keep failing until the next scheduled backup.
                    if attempt >= last:
                        logger.warning(
                            "Media download connection error after %d attempt(s) (%s); leaving it for a future backup run",
                            attempt + 1,
                            type(e).__name__,
                        )
                        raise
                    logger.warning(
                        "Media download connection error (attempt %d/%d); healing and retrying",
                        attempt + 1,
                        MEDIA_REFRESH_MAX_ATTEMPTS,
                    )
                    await self._heal_connection()
            # Defensive: the loop returns on success or raises on the final attempt.
            raise FileReferenceExpiredError(request=None)
        except BaseException:
            # Never leave a partial behind on failure or cancellation.
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise

    async def _verify_and_redownload_media(self) -> None:
        """
        Verify all media files on disk and re-download missing/corrupted ones.

        This method:
        1. Queries all media records marked as downloaded
        2. Checks if files exist on disk
        3. Optionally verifies file size matches DB record
        4. Re-downloads missing/corrupted files from Telegram

        Edge cases handled:
        - File missing on disk: re-download
        - File is 0 bytes: re-download (interrupted download)
        - File size mismatch: re-download (corrupted)
        - Message deleted on Telegram: log warning, skip
        - Chat inaccessible: log warning, skip chat
        - Media expired: log warning, skip
        """
        logger.info("=" * 60)
        logger.info("Starting media verification...")
        if visible_media_root(self.config.media_path) is None:
            # Every stored path would read as missing, and each file would be
            # downloaded again beside the volume instead of onto it.
            logger.warning(
                "Media verification skipped: the media folder is missing, unreadable or empty here. Nothing was changed"
            )
            logger.info("=" * 60)
            return

        media_records = await self.db.get_media_for_verification()
        logger.info(f"Found {len(media_records)} media records to verify")

        missing_files = []
        corrupted_files = []
        skipped_symlinks = 0
        broken_links = 0

        # Phase 1: Check which files need re-downloading
        for record in media_records:
            file_path = record.get("file_path")
            if not file_path:
                continue
            # A location, contact or poll has no file to check. Older releases
            # gave some such rows a .bin path and a link; that path is a
            # leftover, not a missing file.
            if record.get("type") in METADATA_ONLY_MEDIA_TYPES:
                continue

            # Detect "truly missing" via lexists so an existing symlink
            # whose ultimate target is unreachable (e.g. git-annex object
            # outside the bind mount) is not flagged for re-download.
            # Re-downloading it would atomic-rename a regular file on top
            # of the symlink, mutating an archived working tree (issue #143).
            if not os.path.lexists(file_path):
                missing_files.append(record)
                continue

            # Trust symlinks: their content is managed externally and may
            # be unreachable from this process. We cannot meaningfully
            # check size or emptiness without following the link. A link
            # into _shared whose _shared entry is gone is the one exception:
            # nothing anywhere holds its bytes.
            if os.path.islink(file_path):
                if self._broken_shared_link(file_path):
                    broken_links += 1
                    missing_files.append(record)
                else:
                    skipped_symlinks += 1
                continue

            # Check if file is empty (interrupted download)
            if os.path.getsize(file_path) == 0:
                corrupted_files.append(record)
                continue

            # Check file size matches (if we have the expected size)
            expected_size = record.get("file_size")
            if expected_size and expected_size > 0:
                actual_size = os.path.getsize(file_path)
                # Allow 1% tolerance for size differences (encoding variations)
                if abs(actual_size - expected_size) > expected_size * 0.01:
                    corrupted_files.append(record)

        # A missing file is first looked for on disk: under its name elsewhere
        # in _shared, in the chat's other id-form folder, or at another row
        # with the same content hash. Only what has no copy goes to Telegram.
        if missing_files:
            restored = 0
            still_missing = []
            for record in missing_files:
                try:
                    outcome = await repair_media_row(self.db, record, self.config.media_path, refetch=False)
                except Exception as e:
                    logger.warning(f"Could not look for a copy of a missing media file: {type(e).__name__}")
                    outcome = None
                if outcome in (RESTORED, PRESENT):
                    restored += 1
                else:
                    still_missing.append(record)
            missing_files = still_missing
            logger.info(f"Restored {restored} missing media files from copies on disk ({broken_links} broken links)")

        total_issues = len(missing_files) + len(corrupted_files)
        if total_issues == 0:
            msg = "✓ All media files verified - no issues found"
            if skipped_symlinks:
                msg += f" ({skipped_symlinks} symlink entries skipped)"
            logger.info(msg)
            logger.info("=" * 60)
            return

        logger.info(f"Found {len(missing_files)} missing files, {len(corrupted_files)} corrupted files")
        logger.info("Starting re-download process...")

        # Phase 2: Re-download missing/corrupted files
        files_to_redownload = missing_files + corrupted_files

        # Group by chat_id for efficient fetching
        by_chat: dict[int, list[dict]] = {}
        for record in files_to_redownload:
            chat_id = record.get("chat_id")
            if chat_id:
                by_chat.setdefault(chat_id, []).append(record)

        redownloaded = 0
        failed = 0

        for chat_id, records in by_chat.items():
            # Skip media verification for chats in skip list
            if chat_id in self.config.skip_media_chat_ids:
                logger.debug(f"Skipping media verification for chat {chat_id} (in SKIP_MEDIA_CHAT_IDS)")
                continue

            try:
                # Get message IDs to fetch
                message_ids = [r["message_id"] for r in records if r.get("message_id")]
                if not message_ids:
                    continue

                # Fetch messages from Telegram in batch
                try:
                    messages = await call_with_flood_retry(self.client.get_messages, chat_id, ids=message_ids)
                except Exception as e:
                    logger.warning(f"Cannot access chat {chat_id} for media verification: {e}")
                    failed += len(records)
                    continue

                # Create a map of message_id -> message
                msg_map = {}
                for msg in messages:
                    if msg:  # msg can be None if message was deleted
                        msg_map[msg.id] = msg

                # Re-download each file
                for record in records:
                    msg_id = record.get("message_id")
                    msg = msg_map.get(msg_id)

                    if not msg:
                        logger.warning(f"Message {msg_id} in chat {chat_id} was deleted - cannot recover media")
                        failed += 1
                        continue

                    if not msg.media:
                        logger.warning(f"Message {msg_id} no longer has media - cannot recover")
                        failed += 1
                        continue

                    backup_path = None
                    try:
                        # An edit replaced this message's media since the record
                        # was written: the record is kept as a media version with
                        # the file it names, and the new media is downloaded into
                        # the row by _process_media below. Its file is not the
                        # one to replace, so it is not moved aside.
                        replaced = await self._keep_replaced_media(msg, chat_id, "backup")
                        if replaced:
                            # The edit that replaced it moves edit_date, as the
                            # sync and the listener move it.
                            await self._apply_edit(msg, chat_id, "backup", media_changed=True)
                        # Move the suspect file aside rather than deleting it: the
                        # re-download can still fail, and a partially readable file
                        # is better than none. It is removed once a replacement is
                        # safely on disk.
                        # A broken link is not set aside (os.path.exists is
                        # False for it): it holds nothing, and the download
                        # fills its _shared entry in place.
                        file_path = record.get("file_path")
                        if not replaced and file_path and os.path.exists(file_path):
                            backup_path = f"{file_path}.verify-bak"
                            os.replace(file_path, backup_path)

                        # Re-download using existing method
                        result = self._fill_broken_row_path(record, await self._process_media(msg, chat_id))
                        if result and result.get("downloaded"):
                            # Insert media record (message already exists for re-downloads).
                            # The file id keeps an old version's file out of the current row.
                            self._name_media_file(result, msg)
                            await self.db.insert_media(result)
                            redownloaded += 1
                            logger.debug(f"Re-downloaded media for message {msg_id}")
                            if backup_path and os.path.exists(backup_path):
                                os.remove(backup_path)
                        else:
                            failed += 1
                            logger.warning(f"Failed to re-download media for message {msg_id}")
                            self._restore_verify_backup(backup_path, file_path)
                    except Exception as e:
                        failed += 1
                        logger.error(f"Error re-downloading media for message {msg_id}: {e}")
                        self._restore_verify_backup(backup_path, record.get("file_path"))

            except Exception as e:
                logger.error(f"Error processing chat {chat_id} for media verification: {e}")
                failed += len(records)

        logger.info("=" * 60)
        logger.info("Media verification completed!")
        logger.info(f"Re-downloaded: {redownloaded} files")
        logger.info(f"Failed/Unrecoverable: {failed} files")
        logger.info("=" * 60)

    def _broken_shared_link(self, path: str | None) -> str | None:
        """The missing ``_shared`` entry behind a broken chat-folder link, or None."""
        if not path:
            return None
        return broken_shared_link_target(path, os.path.join(self.config.media_path, "_shared"))

    def _fill_broken_row_path(self, existing: dict | None, result: dict | None) -> dict | None:
        """Put a fresh download under the broken link the row already names.

        A row whose link lost its ``_shared`` file keeps that ``file_path``.
        The download names its file after the current Telegram file name,
        which can differ from the name the link holds (legacy or renamed
        files), so the bytes are also placed at the link's own target. That
        link, and every other link to the same target, resolve again, and the
        row keeps the path it had.
        """
        if not isinstance(existing, dict) or not isinstance(result, dict) or not result.get("downloaded"):
            return result
        old_path = resolve_stored_media_path(existing.get("file_path"), self.config.media_path)
        missing_target = self._broken_shared_link(old_path)
        new_path = resolve_stored_media_path(result.get("file_path"), self.config.media_path)
        if not missing_target or not new_path or not os.path.isfile(new_path):
            return result
        try:
            place_copy(new_path, missing_target)
        except FileExistsError:
            pass  # restored meanwhile
        except OSError as e:
            # Type only: the path carries the chat-id folder.
            logger.warning(f"Could not restore the file behind a broken media link: {type(e).__name__}")
            return result
        return {**result, "file_path": existing["file_path"]}

    @staticmethod
    def _restore_verify_backup(backup_path: str | None, file_path: str | None) -> None:
        """Put a set-aside file back when its re-download did not produce a replacement."""
        if not backup_path or not file_path or not os.path.exists(backup_path):
            return
        if os.path.exists(file_path):
            # A replacement did land, so the set-aside copy is redundant.
            try:
                os.remove(backup_path)
            except OSError:
                pass
            return
        try:
            os.replace(backup_path, file_path)
        except OSError as e:
            logger.warning("Could not restore %s after a failed re-download: %s", file_path, e)

    async def _normalize_filter_ids(self) -> None:
        """Auto-correct configured chat ids that lack the -100 prefix, against the
        archived chats, before any filtering this run. Best effort; counts only."""
        try:
            corrected, unresolved = self.config.normalize_filter_ids(await self.db.get_chat_ids())
        except Exception as e:
            logger.debug("Filter id normalization skipped: %s", type(e).__name__)
            return
        if not isinstance(corrected, int):
            return  # a mocked config in tests
        if corrected:
            logger.warning(
                f"Capture filters: auto-corrected {corrected} id entr{'y' if corrected == 1 else 'ies'} "
                "to the marked (channel/supergroup) format"
            )
        if unresolved:
            logger.info(
                f"Capture filters: {unresolved} configured id entr{'y' if unresolved == 1 else 'ies'} "
                "not in the archive yet"
            )

    async def _reconcile_media_skip_reasons(self) -> None:
        """Classify not-downloaded media by the current settings (size cap, media
        filter) so the viewer says why a file is absent instead of promising a
        download. Best effort: a failure here must never stop the backup."""
        try:
            counts = await self.db.reconcile_media_skip_reasons(
                self.config.get_max_media_size_bytes(),
                filters_active=bool(self.config.download_media_types or self.config.download_document_mime_types),
            )
        except Exception as e:
            logger.warning(f"Could not reconcile media skip reasons: {e}")
            return
        # isinstance: many tests wire ``db`` as a bare AsyncMock.
        if isinstance(counts, dict) and any(counts.values()):
            logger.info("Media skip reasons: %s", ", ".join(f"{k} {v}" for k, v in counts.items() if v))

    async def _handle_excluded_chats(self, excluded_chat_ids: set[int]) -> None:
        """Skip excluded chats; delete their archived data only on request.

        Excluding a chat stops capturing it. What the archive already holds for it
        (rows, media folder, avatars) is deleted only when EXCLUDE_DELETE_EXISTING
        is set; by default it stays. Logs a count, never the chat ids.
        """
        if not excluded_chat_ids:
            return
        if not getattr(self.config, "exclude_delete_existing", False):
            logger.info(
                f"{len(excluded_chat_ids)} excluded chat(s) keep their archived rows and files "
                "(EXCLUDE_DELETE_EXISTING=false)"
            )
            return
        logger.info(f"Deleting {len(excluded_chat_ids)} explicitly excluded chats from database...")
        for chat_id in excluded_chat_ids:
            try:
                # The chat's earlier media and later poll/preview states hang off
                # its messages and are not cascaded on SQLite.
                await self.db.delete_chat_edit_history(chat_id)
                await self.db.delete_chat_and_related_data(chat_id, self.config.media_path)
            except Exception as e:
                logger.error(f"Error deleting chat {chat_id}: {e}", exc_info=True)

    async def _backup_dialog(self, dialog, is_archived: bool = False) -> int:
        """
        Backup a single dialog (chat).

        Args:
            dialog: Dialog object from Telegram
            is_archived: Whether this dialog is from the archived folder

        Returns:
            Number of new messages backed up
        """
        entity = dialog.entity
        # Use marked ID (with -100 prefix for channels/supergroups) for consistency
        chat_id = self._get_marked_id(entity)

        # Save chat information
        chat_data = self._extract_chat_data(entity, is_archived=is_archived)
        await self.db.upsert_chat(chat_data)
        # A deleted account sends no more messages, so the sender path never
        # writes its users row again. Record the deletion there from the dialog.
        # Best effort: a failed users row must never cost the chat its messages.
        if chat_data.get("account_deleted") is True:
            try:
                sender_data = self._extract_user_data(entity)
                if sender_data:
                    await self.db.upsert_user(sender_data)
            except Exception as e:
                logger.warning(f"Could not record the deleted account on its user row: {e.__class__.__name__}")

        # Fetch forum topics early (cheap, message-independent API call) so the viewer
        # shows the topic list immediately, before the slow media backfill (issue #200).
        # Same forum-detection guard as the end-of-run backstop loop in backup_all.
        if isinstance(entity, Channel) and getattr(entity, "forum", False):
            try:
                await self._backup_forum_topics(chat_id, entity)
            except Exception as e:
                logger.warning(f"Early forum-topic fetch failed for chat (will retry at end of run): {e}")

        # Clean up existing media if this chat is in the skip list (once per session)
        if (
            chat_id in self.config.skip_media_chat_ids
            and self.config.skip_media_delete_existing
            and chat_id not in self._cleaned_media_chats
        ):
            await self._cleanup_existing_media(chat_id)
            self._cleaned_media_chats.add(chat_id)

        # Ensure profile photos for users and groups/channels are backed up.
        # This runs on every dialog backup but only downloads new files when
        # Telegram reports a different profile photo.
        try:
            await self._ensure_profile_photo(entity, chat_id)
        except Exception as e:
            logger.error(f"Error downloading profile photo for {chat_id}: {e}", exc_info=True)

        # Get last synced message ID for incremental backup
        last_message_id = await self.db.get_last_message_id(chat_id)

        # Messages an earlier run had to skip sit behind the cursor, so the sweep
        # below will never see them again. Retry them first.
        try:
            await self._retry_skipped_messages(chat_id, entity)
        except (FloodWaitError, FloodPremiumWaitError, ConnectionError, TimeoutError):
            raise
        except Exception as e:
            logger.warning(f"Could not retry previously skipped messages for chat {chat_id}: {e}")

        # Fetch oldest-first from just after the last synced message, for both the
        # initial and the incremental run.
        #
        # This used to walk newest-first on the incremental path and break at the
        # cursor. That made `running_max_id` the newest id in the chat from the very
        # first message, so a mid-run checkpoint wrote a cursor ahead of everything
        # the run had not committed yet: if the run then died, every message between
        # the old cursor and the oldest committed batch was skipped forever, and
        # gap-fill only notices holes larger than GAP_THRESHOLD. Ascending order
        # makes the same checkpoint value a true monotonic cursor — it can only name
        # messages already written — and it lets an aborted run keep its progress.
        batch_data: list[dict] = []
        batch_size = self.config.batch_size
        checkpoint_interval = self.config.checkpoint_interval
        grand_total = 0
        uncheckpointed_count = 0
        batches_since_checkpoint = 0
        running_max_id = last_message_id
        skipped_ids: list[int] = []

        async for message in iter_messages_with_flood_retry(
            self.client, entity, min_id=last_message_id, reverse=True
        ):
            msg_data = await self._process_message_isolated(message, chat_id)
            if msg_data is None:
                # One unreadable message must not cost the rest of the chat. Record
                # it for a retry next run and keep going; the cursor may still pass
                # it, because the skip is durable.
                skipped_ids.append(message.id)
                running_max_id = max(running_max_id, message.id)
                continue
            batch_data.append(msg_data)
            running_max_id = max(running_max_id, message.id)

            if len(batch_data) >= batch_size:
                await self._commit_batch(batch_data, chat_id)
                count = len(batch_data)
                grand_total += count
                uncheckpointed_count += count
                batches_since_checkpoint += 1
                logger.info(f"  → Processed {grand_total} messages...")
                # Checkpoint sync_status every checkpoint_interval batches so a
                # crash only re-fetches since the last checkpoint, not the whole chat.
                if batches_since_checkpoint >= checkpoint_interval:
                    # Persist the skips first: the cursor must never move past a
                    # message whose skip record did not make it to disk, or that
                    # message is lost silently. A failed write aborts the dialog,
                    # leaving the cursor where it was, so the next run re-reads it.
                    await self._persist_skipped_messages(chat_id, skipped_ids)
                    skipped_ids = []
                    await self.db.update_sync_status(chat_id, running_max_id, uncheckpointed_count)
                    uncheckpointed_count = 0
                    batches_since_checkpoint = 0
                batch_data = []

        # Flush remaining messages
        if batch_data:
            await self._commit_batch(batch_data, chat_id)
            count = len(batch_data)
            grand_total += count
            uncheckpointed_count += count

        # Final checkpoint: persist remaining un-checkpointed messages, or a
        # cursor that advanced without persisting new messages. Skips go first,
        # for the same reason as at the mid-run checkpoint.
        await self._persist_skipped_messages(chat_id, skipped_ids)
        if uncheckpointed_count > 0 or (grand_total == 0 and running_max_id > last_message_id):
            await self.db.update_sync_status(chat_id, running_max_id, uncheckpointed_count)

        # Sync deletions and edits if enabled (expensive!)
        if self.config.sync_deletions_edits:
            await self._sync_deletions_and_edits(chat_id, entity)

        # Always sync pinned messages to keep them up-to-date
        await self._sync_pinned_messages(chat_id, entity)

        return grand_total

    async def _process_message(self, message: Message, chat_id: int) -> dict:
        """Extract one message for the sweep, completing a truncated tree first.

        Telegram delivers a long Rich Text Editor message with a partial block
        tree (``part=True``); the rest of it is fetched here so the sweep
        stores the whole text. When the fetch fails the tree stays partial and
        the row says so, so an archived text that starts with this one stays.
        """
        whole = await complete_rich_message(self.client, message)
        message_data = await super()._process_message(message, chat_id)
        message_data["text_may_be_truncated"] = not whole
        _flag_reaction_snapshot(message, message_data)
        return message_data

    async def _process_message_isolated(self, message, chat_id: int) -> dict | None:
        """Extract one message, returning None when only that message failed.

        A single unreadable message used to abort the whole dialog and discard the
        batch it was in. Most failures are specific to one message — a malformed
        document, an expired media reference, an oddly shaped service action — so
        they are contained here. Failures that say something about the run rather
        than the message are re-raised, because continuing past them would either
        hammer Telegram or quietly skip healthy messages:

        - flood waits and connection loss: the next messages would fail the same way;
        - auth failures: the session is gone, nothing further will succeed;
        - stall-guard timeouts and cancellation: the guard is deliberately stopping us.
        """
        try:
            return await self._process_message(message, chat_id)
        except (
            FloodWaitError,
            FloodPremiumWaitError,
            AuthKeyError,
            UnauthorizedError,
            UserDeactivatedError,
            ConnectionError,
            TimeoutError,
            asyncio.CancelledError,
        ):
            raise
        except Exception as e:
            logger.warning(
                "Skipping message %s in chat %s after an extraction error: %s", message.id, chat_id, e
            )
            return None

    async def _persist_skipped_messages(self, chat_id: int, skipped_ids: list[int]) -> None:
        """Record messages this run could not extract, so the next run can retry them.

        Stored in the metadata key-value table rather than a new column, so this
        needs no migration. Each id carries an attempt count; after
        ``_MAX_SKIP_ATTEMPTS`` it is left in place as a permanent marker instead of
        being retried forever.
        """
        if not skipped_ids:
            return
        key = f"skipped_messages:{chat_id}"
        raw = await self.db.get_metadata(key)
        try:
            skips: dict[str, int] = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            skips = {}
        for message_id in skipped_ids:
            skips[str(message_id)] = min(skips.get(str(message_id), 0) + 1, _MAX_SKIP_ATTEMPTS)
        await self.db.set_metadata(key, json.dumps(skips))
        logger.warning(
            "Recorded %d message(s) skipped in chat %s for retry on the next run", len(skipped_ids), chat_id
        )

    async def _retry_skipped_messages(self, chat_id: int, entity) -> int:
        """Re-fetch messages an earlier run had to skip. Returns how many were recovered.

        The cursor has already moved past these ids, so they are invisible to the
        normal sweep and gap-fill only sees holes larger than its threshold.
        """
        key = f"skipped_messages:{chat_id}"
        raw = await self.db.get_metadata(key)
        if not raw:
            return 0
        try:
            skips: dict[str, int] = json.loads(raw)
        except (TypeError, ValueError):
            return 0

        pending = [int(mid) for mid, attempts in skips.items() if attempts < _MAX_SKIP_ATTEMPTS]
        if not pending:
            return 0

        batch = pending[:_MAX_SKIP_RETRY_BATCH]
        messages = await call_with_flood_retry(self.client.get_messages, entity, ids=batch)
        # Pair by id, never by position: Telegram omits ids it will not return
        # rather than leaving a None slot, so a positional pairing would process one
        # message's content under another's id and drop the omitted one for good —
        # exactly the loss these records exist to prevent.
        by_id = {message.id: message for message in (messages or []) if message is not None}

        recovered: list[dict] = []
        for message_id in batch:
            message = by_id.get(message_id)
            if message is None:
                # Omitted, deleted upstream, or still unavailable. Count it rather
                # than condemning it immediately; the attempt bound ends it.
                skips[str(message_id)] = min(skips.get(str(message_id), 0) + 1, _MAX_SKIP_ATTEMPTS)
                continue
            msg_data = await self._process_message_isolated(message, chat_id)
            if msg_data is None:
                skips[str(message_id)] = min(skips.get(str(message_id), 0) + 1, _MAX_SKIP_ATTEMPTS)
                continue
            recovered.append(msg_data)
            skips.pop(str(message_id), None)

        if recovered:
            await self._commit_batch(recovered, chat_id)
            logger.info("Recovered %d previously skipped message(s) in chat %s", len(recovered), chat_id)
        await self.db.set_metadata(key, json.dumps(skips))
        return len(recovered)

    async def _commit_batch(self, batch_data: list[dict], chat_id: int) -> None:
        """Persist a batch of processed messages, their media and reactions to the DB."""
        await self.db.insert_messages_batch(batch_data)
        await note_message_custom_emoji(self.db, batch_data)

        for msg in batch_data:
            if msg.get("_media_data"):
                await self.db.insert_media(msg["_media_data"])

        await self._reconcile_batch_reactions(batch_data, chat_id)

    async def _reconcile_batch_reactions(self, batch_data: list[dict], chat_id: int) -> None:
        """Bring each message's stored reactions to its snapshot, keeping what was taken back.

        ``reactions`` None means extraction failed: nothing is reconciled, so
        a shape Telethon changed can never mark a valid reaction as taken
        back. An empty snapshot takes reactions back only when
        ``_flag_reaction_snapshot`` found it full (a read that carries the
        message's reactions, ``reactions`` None there meaning none), and only
        when rows are stored, so one batched probe skips the reaction-free
        majority. A ``min`` snapshot is partial (Telegram may leave out this
        account's own reaction), so it is stored only for a message with no
        rows yet, where it can add reactions and never mark one as taken back.
        With rows it waits for a full snapshot.
        """
        probe_ids: list[int] = []
        for msg in batch_data:
            observed = msg.get("reactions")
            if msg.get("_reactions_min"):
                if observed:
                    probe_ids.append(msg["id"])
            elif observed == [] and msg.get("_reactions_full") is True:
                probe_ids.append(msg["id"])
        stored_ids: set[int] = set()
        if probe_ids:
            stored_ids = await self.db.get_message_ids_with_reaction_rows(chat_id, probe_ids)

        for msg in batch_data:
            observed = msg.get("reactions")
            if observed is None:
                continue
            if msg.get("_reactions_min"):
                if not observed or msg["id"] in stored_ids:
                    continue
            elif not observed and (msg.get("_reactions_full") is not True or msg["id"] not in stored_ids):
                continue
            await self.db.reconcile_reactions(
                msg["id"], chat_id, _reaction_rows(observed), mark_removed=True, source="backup"
            )

    async def _fill_gap_range(self, entity, chat_id: int, gap_start: int, gap_end: int) -> int:
        """Fetch messages for a single gap range and insert them.

        Args:
            entity: Telegram entity for the chat.
            chat_id: Marked chat ID.
            gap_start: Last message ID before the gap (exclusive lower bound).
            gap_end: First message ID after the gap (exclusive upper bound).

        Returns:
            Number of messages recovered.
        """
        batch_data: list[dict] = []
        batch_size = self.config.batch_size
        total = 0

        async for message in iter_messages_with_flood_retry(
            self.client, entity, min_id=gap_start, max_id=gap_end, reverse=True
        ):
            msg_data = await self._process_message(message, chat_id)
            batch_data.append(msg_data)

            if len(batch_data) >= batch_size:
                await self._commit_batch(batch_data, chat_id)
                total += len(batch_data)
                batch_data = []

        if batch_data:
            await self._commit_batch(batch_data, chat_id)
            total += len(batch_data)

        return total

    async def _fill_gaps(self, chat_id: int | None = None, force: bool = False) -> dict:
        """Detect and fill message gaps for backed-up chats.

        Gaps a previous run fetched cleanly and found empty (deleted messages)
        are skipped, so each run only asks Telegram about new or changed gaps.

        Args:
            chat_id: If provided, scan only this chat. Otherwise scan all.
            force: Re-check gaps already recorded as empty.

        Returns:
            Summary dict with total_gaps, total_recovered, per_chat details.
        """
        threshold = self.config.gap_threshold

        if chat_id:
            chat_ids = [chat_id]
        else:
            chat_ids = await self.db.get_chats_with_messages()

        total_gaps = 0
        total_recovered = 0
        known_empty_skipped = 0
        per_chat: list[dict] = []

        for cid in chat_ids:
            gaps = await self.db.detect_message_gaps(cid, threshold)
            if gaps and not force:
                known_empty = await self.db.get_empty_gaps(cid)
                unchecked = [g for g in gaps if (g[0], g[1]) not in known_empty]
                known_empty_skipped += len(gaps) - len(unchecked)
                gaps = unchecked
            if not gaps:
                continue

            total_gaps += len(gaps)
            chat_recovered = 0

            try:
                entity = await call_with_flood_retry(self.client.get_entity, cid)
            except (
                ChannelPrivateError,
                ChatForbiddenError,
                ChatIdInvalidError,
                PeerIdInvalidError,
                UserBannedInChannelError,
            ):
                # Terminal peer errors: the identifier is permanently invalid or
                # inaccessible. Skip immediately instead of surfacing a scary ERROR,
                # so whitelist gap sweeps move on cleanly.
                logger.warning(f"Gap-fill: skipping chat {cid} (no access)")
                continue
            except ValueError:
                # Telethon raises a bare ValueError ("Could not find the input
                # entity for ...") when a peer can't be resolved from the session
                # cache and can't be fetched (e.g. a user with no shared dialog).
                # That is a benign, expected skip — not an error worth alarming on.
                logger.warning(f"Gap-fill: skipping chat {cid} (peer not resolvable)")
                continue
            except (TimeoutError, RPCError, ConnectionError, OSError) as e:
                logger.error(f"Gap-fill: connection error getting entity for chat {cid}: {e}")
                await self._heal_or_end_run()
                continue
            except Exception as e:
                logger.error(f"Gap-fill: cannot get entity for chat {cid}: {e}")
                continue

            chat_name = self._get_chat_name(entity)
            logger.info(f"Gap-fill: chat {cid} — {len(gaps)} gap(s) detected")

            for gap_start, gap_end, gap_size in gaps:
                logger.info(f"  → Gap [{gap_start}..{gap_end}] (~{gap_size} IDs missing)")
                try:
                    recovered = await self._fill_gap_range(entity, cid, gap_start, gap_end)
                    chat_recovered += recovered
                    if recovered > 0:
                        logger.info(f"    Recovered {recovered} messages")
                    else:
                        logger.info("    No messages found (likely deleted)")
                        # Only a fetch that finished without error proves the gap is empty
                        await self.db.mark_gap_empty(cid, gap_start, gap_end)
                except (TimeoutError, RPCError, ConnectionError, OSError) as e:
                    logger.error(f"    Connection error filling gap: {e}")
                    await self._heal_or_end_run()
                except Exception as e:
                    logger.error(f"    Error filling gap: {e}", exc_info=True)

            total_recovered += chat_recovered
            per_chat.append({
                "chat_id": cid,
                "chat_name": chat_name,
                "gaps": len(gaps),
                "recovered": chat_recovered,
            })

        summary = {
            "chats_scanned": len(chat_ids),
            "chats_with_gaps": len(per_chat),
            "total_gaps": total_gaps,
            "known_empty_skipped": known_empty_skipped,
            "total_recovered": total_recovered,
            "details": per_chat,
        }

        logger.info("=" * 60)
        logger.info("Gap-fill completed!")
        logger.info(f"Chats scanned: {summary['chats_scanned']}")
        logger.info(f"Chats with gaps: {summary['chats_with_gaps']}")
        logger.info(f"Total gaps: {summary['total_gaps']}")
        logger.info(f"Gaps skipped (already found empty): {known_empty_skipped}")
        logger.info(f"Messages recovered: {summary['total_recovered']}")
        logger.info("=" * 60)

        return summary

    async def _sync_deletions_and_edits(self, chat_id: int, entity):
        """
        Sync deletions and edits for existing messages in the database.

        Args:
            chat_id: Chat ID to sync
            entity: Telegram entity
        """
        # SYNC_DELETIONS_EDITS_DAYS: 0 reads every stored message; N>0 only the
        # messages posted in the last N days, newest first.
        days = sync_deletions_edits_window(self.config)
        if days > 0:
            since = utcnow_naive() - timedelta(days=days)
            local_messages = await self.db.get_messages_sync_data(chat_id, since=since)
            window = f"posted in the last {days:g} days"
        else:
            local_messages = await self.db.get_messages_sync_data(chat_id)
            window = "(all)"
        logger.info(f"  → Syncing deletions and edits for chat {chat_id}: {len(local_messages)} messages {window}")
        if not local_messages:
            return

        local_ids = list(local_messages.keys())
        # Edited rows archived before the edit_hide flag was kept: the flag is
        # filled below from the message fetched anyway, when the date matches.
        unflagged_ids = await self.db.get_unflagged_edit_ids(chat_id)
        total_checked = 0
        total_deleted = 0
        total_updated = 0

        # Process in batches
        batch_size = 100
        for i in range(0, len(local_ids), batch_size):
            batch_ids = local_ids[i : i + batch_size]

            try:
                deleted, updated = await self._sync_message_batch(
                    chat_id, entity, batch_ids, local_messages, unflagged_ids
                )
                total_deleted += deleted
                total_updated += updated
            except Exception as e:
                logger.error(f"Error syncing batch for chat {chat_id}: {e}")

            total_checked += len(batch_ids)
            if total_checked % 1000 == 0:
                logger.info(f"  → Checked {total_checked}/{len(local_ids)} messages for sync...")

        if total_deleted > 0 or total_updated > 0:
            logger.info(f"  → Sync result: {total_deleted} deleted, {total_updated} updated")

    def _older_rotation_entities(
        self,
        dialogs: list,
        backed_up_chat_ids: set[int],
        reached_chat_ids: set[int],
        sync_map: dict[int, int],
    ) -> dict[int, object]:
        """``{chat_id: entity}`` of the chats the older-message rotation may visit this run.

        Every chat this run backed up (smart-skipped ones included), plus the
        selected dialogs an early stop never reached: those are the quiet chats
        whose older messages only the rotation re-checks. An unreached chat
        takes part only when it already has a sync_status row, so a chat the
        archive has never stored gets no rotation row. A chat that failed this
        run (no access, an error) stays out.
        """
        entities: dict[int, object] = {}
        for dialog in dialogs:
            chat_id = self._get_marked_id(dialog.entity)
            if chat_id in backed_up_chat_ids or (chat_id not in reached_chat_ids and chat_id in sync_map):
                entities.setdefault(chat_id, dialog.entity)
        return entities

    async def _rotate_full_sync(self, entities: dict[int, object]) -> None:
        """Re-check a budgeted slice of OLDER messages, rotating over chats.

        With SYNC_DELETIONS_EDITS_DAYS above 0 the per-chat pass reads only the
        window; older messages were re-checked only by a run with DAYS=0, which
        on a large archive takes many hours. SYNC_DELETIONS_EDITS_OLDER_PER_RUN
        spreads that full pass over runs: each run re-checks up to that many
        messages posted before the window, shared across chats, and each
        request to Telegram costs a full batch of 100 from that budget.

        The chats go in order: never completed first (one partway through
        before one not started), then the one whose last completed pass is
        oldest. A chat resumes below its saved cursor, which moves after every
        batch, so a crash loses one batch at most. A chat whose slice reaches
        its oldest message records the completion and starts over at the top
        next time. A batch that fails with an ordinary error is skipped and
        asked again on the chat's next pass; a FloodWait or a lost connection
        stops the rotation with the cursor above that batch, until the next run.
        """
        budget = sync_deletions_edits_older_budget(self.config)
        if budget <= 0 or not entities:
            return
        # Taken after the per-chat window passes, so this bound is a little
        # later than theirs: messages on the boundary are checked twice rather
        # than not at all.
        before = utcnow_naive() - timedelta(days=sync_deletions_edits_window(self.config))
        state = await self.db.get_full_sync_rotation()

        def rotation_order(chat_id: int) -> tuple:
            cursor, completed_at = state.get(chat_id, (None, None))
            return (completed_at is not None, cursor is None, completed_at or datetime.min, chat_id)

        remaining = budget
        checked = deleted = updated = chats_visited = failed = 0
        completed_now: set[int] = set()
        stopped: str | None = None
        for chat_id in sorted(entities, key=rotation_order):
            if remaining <= 0:
                break
            entity = entities[chat_id]
            cursor = state.get(chat_id, (None, None))[0]
            limit = remaining
            chats_visited += 1
            try:
                local_messages = await self.db.get_messages_sync_data(
                    chat_id, before=before, below_id=cursor, limit=limit
                )
                if local_messages:
                    local_ids = list(local_messages)
                    logger.info(f"  → Older-message rotation: checking {len(local_ids)} older messages in a chat")
                    unflagged_ids = await self.db.get_unflagged_edit_ids(
                        chat_id, id_range=(min(local_ids), max(local_ids))
                    )
                    for i in range(0, len(local_ids), 100):
                        batch_ids = local_ids[i : i + 100]
                        # Telegram limits requests, not ids: a short batch costs a
                        # full one, so many small chats cannot stretch a run past
                        # budget / 100 requests.
                        remaining -= max(len(batch_ids), 100)
                        try:
                            batch_deleted, batch_updated = await self._sync_message_batch(
                                chat_id, entity, batch_ids, local_messages, unflagged_ids
                            )
                        except (FloodWaitError, FloodPremiumWaitError) as e:
                            # Telegram wants a longer pause than the retry absorbs:
                            # the cursor stays above this batch and the rest waits a run.
                            stopped = f"a FloodWait ({e.__class__.__name__})"
                            break
                        except (ConnectionError, TimeoutError, OSError) as e:
                            # call_with_flood_retry does not retry a lost
                            # connection, and every later request would fail the
                            # same way: skipping would move cursors past
                            # unchecked messages. Stop, and resume here next run.
                            stopped = f"a connection error ({e.__class__.__name__})"
                            break
                        except (AuthKeyError, UnauthorizedError, UserDeactivatedError) as e:
                            # The session is gone, so nothing further will succeed.
                            # Stop with the cursor unmoved, like a lost connection.
                            stopped = f"an authorization error ({e.__class__.__name__})"
                            break
                        except Exception as e:
                            # Likely to repeat on this batch. Like the window pass,
                            # skip it: the cursor moves past it and the next pass
                            # asks again, so one bad batch cannot stall the chat.
                            logger.error(
                                f"  → Older-message rotation: skipped a batch after an error: "
                                f"{e.__class__.__name__}: {e}"
                            )
                            failed += len(batch_ids)
                        else:
                            checked += len(batch_ids)
                            deleted += batch_deleted
                            updated += batch_updated
                        await self.db.save_full_sync_progress(chat_id, cursor=batch_ids[-1])
                if stopped:
                    logger.warning(
                        f"  → Older-message rotation stopped for this run after {stopped}; "
                        "it resumes at the same message next run"
                    )
                    break
                if len(local_messages) < limit:
                    # Fewer than asked for: the slice reached the chat's oldest message.
                    await self.db.save_full_sync_progress(chat_id, cursor=None, completed_at=utcnow_naive())
                    completed_now.add(chat_id)
            except Exception as e:
                # A database error for one chat keeps its saved progress; the
                # other chats still get the rest of the budget.
                logger.error(
                    f"  → Older-message rotation: error in a chat, its progress is kept: {e.__class__.__name__}: {e}"
                )

        never_completed = sum(
            1 for chat_id in entities if state.get(chat_id, (None, None))[1] is None and chat_id not in completed_now
        )
        logger.info(
            f"Older-message rotation: re-checked {checked} older messages in {chats_visited} chat(s), "
            f"{deleted} deleted, {updated} updated; {len(completed_now)} chat(s) finished a pass, "
            f"{never_completed} of {len(entities)} have not finished one yet"
            + (f"; {failed} skipped after errors, re-checked next pass" if failed else "")
            + (f"; stopped early after {stopped}" if stopped else "")
        )

    async def _sync_message_batch(
        self,
        chat_id: int,
        entity,
        batch_ids: list[int],
        local_messages: dict,
        unflagged_ids: set[int],
    ) -> tuple[int, int]:
        """Check one batch of up to 100 stored ids against Telegram: ``(deleted, updated)``.

        The body of the deletion and edit sync, shared by the per-chat window
        pass and the rotating older-message pass. Raises when the fetch or a
        write fails; the caller decides whether to skip the batch or stop.
        """
        deleted = 0
        updated = 0
        # Fetch current state from Telegram
        remote_messages = await call_with_flood_retry(self.client.get_messages, entity, ids=batch_ids)

        # Telegram may omit ids from the response instead of returning None
        # for them, which shifts every later position: a positional zip
        # would overwrite one message's text with another's or delete a
        # live message. Trust positions only when the response provably
        # lines up; otherwise pair by id and never delete an unmatched id.
        aligned = len(remote_messages) == len(batch_ids) and all(
            remote_msg is None or remote_msg.id == msg_id
            for msg_id, remote_msg in zip(batch_ids, remote_messages)
        )
        if aligned:
            pairs = list(zip(batch_ids, remote_messages))
        else:
            remote_by_id = {m.id: m for m in remote_messages if m is not None}
            pairs = [(msg_id, remote_by_id.get(msg_id)) for msg_id in batch_ids]
            unmatched = sum(1 for _, m in pairs if m is None)
            logger.warning(
                f"  → Sync response misaligned ({unmatched} of {len(batch_ids)} ids unmatched); "
                "no deletions for unmatched ids this run"
            )

        for msg_id, remote_msg in pairs:
            # Check for deletion
            if remote_msg is None:
                if not aligned:
                    continue  # omitted from a misaligned response, not confirmed deleted
                if getattr(self.config, "deletion_mode", "soft") == "soft":
                    # mark_message_deleted defaults deleted_at to now(UTC); this path
                    # doesn't broadcast, so no need to pass an explicit timestamp.
                    await self.db.mark_message_deleted(chat_id, msg_id)
                else:
                    await self.db.delete_message(chat_id, msg_id)
                deleted += 1
                continue

            # Check for edits. Telethon delivers tz-aware UTC datetimes
            # while the archive stores naive UTC — normalize before
            # comparing, otherwise every previously-edited message looks
            # changed on every sync pass and pays a pointless locked
            # update round-trip.
            remote_edit_date = remote_msg.edit_date
            if remote_edit_date is not None and remote_edit_date.tzinfo is not None:
                remote_edit_date = remote_edit_date.replace(tzinfo=None)
            local_edit_date = local_messages[msg_id]

            if remote_edit_date and remote_edit_date == local_edit_date and msg_id in unflagged_ids:
                # Same edit, archived before the flag was kept: fill the
                # flag only. Text, edit_date and versions stay as they are.
                await self.db.fill_edit_hide(chat_id, msg_id, remote_edit_date, message_edit_hide(remote_msg))
            elif remote_edit_date and remote_edit_date != local_edit_date:
                # An edit may have replaced the photo or file: the old
                # media is kept as a version before the text moves, so
                # both carry the date the old state began.
                media_replaced = await self._keep_replaced_media(remote_msg, chat_id, "sync")
                # Update text and edit_date; count only edits the archive
                # actually accepted (the adapter re-checks under lock).
                outcome = await self._apply_edit(remote_msg, chat_id, "sync", media_changed=media_replaced)
                if outcome == "applied":
                    updated += 1
                if media_replaced:
                    await self._download_replaced_media(remote_msg, chat_id)

            # A poll's votes or closing, or a changed link preview, moves no
            # edit_date: the message is in hand, so its state is compared
            # with the newest kept on every pass.
            await self._keep_snapshots(remote_msg, chat_id, "sync")

        return deleted, updated

    async def _keep_replaced_media(self, message: Message, chat_id: int, source: str) -> bool:
        """True when an edit replaced this message's photo or file since it was archived.

        Asks ``keep_replaced_media`` with the file id the message carries now.
        When the archived row holds another file, the row is kept as a media
        version and comes back empty, ready for the new file. This only records
        the replacement; ``_download_replaced_media`` fetches the new file.
        """
        media = getattr(message, "media", None)
        if not media:
            return False
        media_type = self._get_media_type(media)
        telegram_file_id = media_file_id(media)
        if not media_type or telegram_file_id is None:
            return False
        replaced = await self.db.keep_replaced_media(
            chat_id,
            message.id,
            media_type,
            telegram_file_id,
            source=source,
            edit_date=getattr(message, "edit_date", None),
            edit_hide=message_edit_hide(message),
        )
        return replaced is True

    async def _apply_edit(self, message: Message, chat_id: int, source: str, *, media_changed: bool) -> str:
        """Apply a read's text, formatting and edit date to the archived message; the outcome.

        ``media_changed`` says this read's edit replaced the photo or file
        (``_keep_replaced_media``): it moves ``edit_date`` even when the caption
        stayed the same, as the listener does. A Rich Text Editor tree that
        arrived cut short is completed first; when that fails the edit says its
        text may be truncated, so a text that is a prefix of the archived one
        replaces nothing.
        """
        whole = await complete_rich_message(self.client, message)
        formatting = message_formatting(message)
        outcome = await self.db.update_message_text(
            chat_id,
            message.id,
            effective_message_text(message),
            message.edit_date,
            text_may_be_truncated=not whole,
            edit_hide=message_edit_hide(message),
            formatting=formatting,
            source=source,
            media_changed=media_changed,
        )
        await note_entities_custom_emoji(self.db, formatting.get("entities"))
        return outcome

    async def _fetch_custom_emoji(self) -> dict | None:
        """Collect the custom emoji stored before the table existed (once), then fetch pending files.

        Never fails the run. Skipped when the media folder is not visibly
        there, so a file never lands beside a missing volume.
        """
        media_root = visible_media_root(self.config.media_path)
        if media_root is None:
            return None
        try:
            await collect_stored_custom_emoji(self.db)
            counts = await fetch_custom_emoji(self.client, self.db, media_root, call=call_with_flood_retry)
        except Exception as e:
            logger.warning(f"Custom emoji fetch failed: {type(e).__name__}")
            return None
        if counts["asked"]:
            logger.info(
                f"Custom emoji: {counts['saved']} saved, {counts['present']} already there, "
                f"{counts['unavailable']} unavailable, {counts['unsupported'] + counts['oversize']} skipped, "
                f"{counts['failed']} failed, {counts['deferred']} deferred"
            )
        if counts["flood_wait_seconds"]:
            logger.warning(f"Custom emoji paused for {counts['flood_wait_seconds']}s after a FloodWait; next run")
        return counts

    @staticmethod
    def _name_media_file(media_data: dict, message: Message, source: str = "backup") -> None:
        """Add the file's identity, and the date and path to keep it under, to a media row about to be written."""
        media_data.setdefault("telegram_file_id", media_file_id(getattr(message, "media", None)))
        media_data.setdefault("version_date", media_read_date(message))
        media_data.setdefault("version_source", source)

    async def _download_replaced_media(self, message: Message, chat_id: int) -> None:
        """Fetch the media an edit put in place of the kept one.

        The same rules as any download: nothing for a chat in
        SKIP_MEDIA_CHAT_IDS (the row keeps the new file's identity and no file),
        and _process_media applies MAX_MEDIA_SIZE_MB and DOWNLOAD_MEDIA_TYPES.
        """
        if not self.config.should_download_media_for_chat(chat_id):
            return
        result = await self._process_media(message, chat_id)
        if result:
            self._name_media_file(result, message, "sync")
            await self.db.insert_media(result)

    async def _keep_snapshots(self, message: Message, chat_id: int, source: str) -> None:
        """Keep the poll or link-preview state a read shows when it differs from the newest kept.

        ``raw_data`` keeps the first capture; ``record_message_snapshots`` adds
        a ``message_snapshots`` row for a later state and nothing when it
        matches. Live locations are not followed.
        """
        observed = {}
        poll = extract_media_poll(getattr(message, "media", None))
        if poll is not None:
            observed["poll"] = poll
        preview = extract_webpage_preview(message)
        if preview is not None:
            observed["preview"] = preview
        if observed:
            await self.db.record_message_snapshots(chat_id, message.id, observed, source=source)

    async def backfill_details(self, chat_id: int | None = None, apply: bool = False) -> dict:
        """Re-read from Telegram the edit flag older releases did not keep.

        Messages archived before migration 021 have an ``edit_date`` and no
        ``edit_hide``, so a reaction Telegram hid shows as an edit (a pencil
        with no history). This asks Telegram for those messages again, in
        batches of ``DETAILS_BACKFILL_BATCH`` with a pause between calls, and
        fills the flag through ``fill_edit_hide``, the write the sync uses, only
        when Telegram returns the ``edit_date`` the archive holds. Text, dates,
        versions and every other stored field stay as they are. A later edit
        time is counted (``date_changed``) and left for the sync, which records
        it as an edit. A message with a kept version keeps its pencil and is
        not listed.

        Explicit only: never run by a backup, the scheduler or a migration.
        Without ``apply`` it reads and counts but writes nothing. The rows still
        missing a flag are the work list, so an interrupted run resumes by
        running again and a second run fills nothing new. A FloodWait that
        ``call_with_flood_retry`` could not sleep out stops the run
        (``flood_wait_seconds``) rather than send more requests Telegram will
        refuse. Counts only are logged, never ids.
        """
        chats = [chat_id] if chat_id is not None else sorted(await self.db.get_chats_with_messages())
        summary = _empty_details_backfill_summary()
        edits = summary["edits"]
        prefix = "" if apply else "[DRY RUN] "
        logger.info(f"{prefix}Backfilling edit flags across {len(chats)} chat(s)...")
        first_call = True
        for chat in chats:
            if summary["flood_wait_seconds"]:
                break
            # {message_id: the edit_date the archive holds}
            unflagged = dict(await self.db.get_edit_hide_backfill_rows(chat))
            if not unflagged:
                continue
            summary["chats_scanned"] += 1
            ids = sorted(unflagged)
            try:
                entity = await call_with_flood_retry(self.client.get_entity, chat)
            except (FloodWaitError, FloodPremiumWaitError) as e:
                summary["flood_wait_seconds"] = e.seconds
                break
            except (
                ChannelPrivateError,
                ChatForbiddenError,
                ChatIdInvalidError,
                PeerIdInvalidError,
                UserBannedInChannelError,
            ) as e:
                summary["chats_unavailable"] += 1
                edits["not_served"] += len(ids)
                logger.warning(f"A chat is no longer served by Telegram ({type(e).__name__}); skipped")
                continue
            except Exception as e:
                summary["errors"] += 1
                logger.warning(f"Could not reach a chat ({type(e).__name__}); its rows stay for the next run")
                continue
            for start in range(0, len(ids), DETAILS_BACKFILL_BATCH):
                batch = ids[start : start + DETAILS_BACKFILL_BATCH]
                if not first_call:
                    await asyncio.sleep(DETAILS_BACKFILL_PAUSE_SECONDS)
                first_call = False
                try:
                    messages = await call_with_flood_retry(self.client.get_messages, entity, ids=batch)
                except (FloodWaitError, FloodPremiumWaitError) as e:
                    summary["flood_wait_seconds"] = e.seconds
                    break
                except Exception as e:
                    # The rows stay on the work list for the next run.
                    summary["errors"] += 1
                    logger.warning(f"Could not read a batch of messages ({type(e).__name__})")
                    continue
                # Matched by id, never by position.
                by_id = {getattr(m, "id", None): m for m in messages or [] if m is not None}
                for message_id in batch:
                    await self._backfill_edit_hide(
                        chat, message_id, unflagged[message_id], by_id.get(message_id), apply, edits
                    )
        if summary["flood_wait_seconds"]:
            logger.warning(
                f"{prefix}Details backfill stopped after a FloodWait of {summary['flood_wait_seconds']}s; "
                "run again later"
            )
        logger.info(
            f"{prefix}Details backfill done: edit flags {edits['hidden']} hidden, {edits['shown']} shown, "
            f"{edits['date_changed']} with a later edit time, {edits['already_filled']} filled meanwhile, "
            f"{edits['not_served']} not served; {summary['chats_unavailable']} chat(s) unavailable, "
            f"{summary['errors']} error(s)"
        )
        return summary

    async def _backfill_edit_hide(
        self,
        chat: int,
        message_id: int,
        stored_edit_date: datetime,
        message: object | None,
        apply: bool,
        edits: dict,
    ) -> None:
        """Fill the unknown edit flag of one listed row from Telegram's read, and count it.

        Only for the edit_date the archive holds: a later one is a new edit the
        sync records, and its flag belongs to that edit.
        """
        if message is None:
            edits["not_served"] += 1
            return
        remote_edit_date = getattr(message, "edit_date", None)
        if remote_edit_date is not None and remote_edit_date.tzinfo is not None:
            remote_edit_date = remote_edit_date.replace(tzinfo=None)
        if remote_edit_date != stored_edit_date:
            edits["date_changed"] += 1
            return
        edit_hide = message_edit_hide(message)
        if apply and not await self.db.fill_edit_hide(chat, message_id, remote_edit_date, edit_hide):
            # Another writer filled the flag or moved the edit since the list was read.
            edits["already_filled"] += 1
            return
        edits["hidden" if edit_hide else "shown"] += 1

    # ------------------------------------------------------------------
    # backfill-payloads: locations, venues, live locations and contacts
    # ------------------------------------------------------------------

    async def backfill_payloads(self, chat_id: int | None = None, apply: bool = False) -> dict:
        """Re-read from Telegram the location and contact payloads and map pictures older rows lack.

        Messages archived before these payloads were kept have a ``geo`` or
        ``contact`` media row and no ``raw_data`` key, so the viewer cannot
        draw their card. This asks Telegram for those messages again, in
        batches of ``DETAILS_BACKFILL_BATCH`` with a pause between calls, and
        adds only the missing key (``_add_missing_raw_data_keys``): text,
        dates, reactions and every key already there stay as they are.

        On the same reads, a location, a venue or a live location with a point
        and no map picture gets its picture (``_backfill_map``), at most
        ``MAP_PREVIEW_BACKFILL_MAX_PER_RUN`` per run and only where
        DOWNLOAD_MEDIA and SKIP_MEDIA_CHAT_IDS let the backup fetch media and
        the media folder is visibly there; the rest are counted as deferred.
        A contact row's leftover vCard path is cleared once its content is in
        raw_data, read from Telegram or, when Telegram no longer serves it,
        from the vCard file itself (``_leftover_path_action``). Files on disk
        are never touched.

        Explicit only: never run by a backup, the scheduler or a migration.
        Without ``apply`` it reads and counts but writes nothing and fetches no
        picture. The rows still missing something are the work list, so an
        interrupted run resumes by running again and a second run adds nothing
        new. A FloodWait that ``call_with_flood_retry`` (or a map picture)
        could not sleep out stops the run (``flood_wait_seconds``). Counts only
        are logged: a location or a phone number is message content.
        """
        groups = await self._payload_backfill_rows(chat_id)
        summary = _empty_payload_backfill_summary()
        kinds, maps = summary["kinds"], summary["maps"]
        prefix = "" if apply else "[DRY RUN] "
        logger.info(f"{prefix}Backfilling location and contact payloads across {len(groups)} chat(s)...")
        media_root = visible_media_root(self.config.media_path)
        if media_root is None:
            logger.warning(
                f"{prefix}The media folder is missing, unreadable or empty here; every leftover path is kept "
                "and no map picture is fetched"
            )
        self._map_previews_paused = False
        self._map_backfill_attempts = 0
        # Rows read this run that may fetch a picture: a row listed only for
        # its picture is read only while this is under the cap.
        map_slots_taken = 0
        first_call = True

        for chat in sorted(groups):
            if summary["flood_wait_seconds"]:
                break
            rows = groups[chat]
            maps_allowed = media_root is not None and bool(self.config.should_download_media_for_chat(chat))
            if not maps_allowed:
                if media_root is None:
                    # Left for a run that can store them: deferred, never "done".
                    maps["deferred"] += sum(1 for row in rows if row["needs_map"])
                rows = [row for row in rows if not row["has_payload"] or row["file_path"]]
                for row in rows:
                    row["needs_map"] = False
            if not rows:
                continue
            summary["chats_scanned"] += 1
            for row in rows:
                row["maps_allowed"] = maps_allowed
                if row["has_payload"] and row["file_path"]:
                    kinds[row["type"]]["already_present"] += 1
            to_read: dict[int, list[dict]] = {}
            for row in rows:
                map_only = row["has_payload"] and not row["file_path"] and row["needs_map"]
                if map_only and map_slots_taken >= MAP_PREVIEW_BACKFILL_MAX_PER_RUN:
                    maps["deferred"] += 1
                    continue
                if maps_allowed and (row["needs_map"] or (not row["has_payload"] and row["type"] in MAP_PREVIEW_TYPES)):
                    map_slots_taken += 1
                if not row["has_payload"] or row["needs_map"]:
                    to_read.setdefault(row["message_id"], []).append(row)

            # Message ids Telegram never answered for: their paths stay this run.
            unanswered: set[int] = set()
            if to_read:
                ids = sorted(to_read)
                entity = None
                try:
                    entity = await call_with_flood_retry(self.client.get_entity, chat)
                except (FloodWaitError, FloodPremiumWaitError) as e:
                    summary["flood_wait_seconds"] = e.seconds
                    break
                except (
                    ChannelPrivateError,
                    ChatForbiddenError,
                    ChatIdInvalidError,
                    PeerIdInvalidError,
                    UserBannedInChannelError,
                ) as e:
                    # A refusal: Telegram answered that it no longer serves this chat.
                    summary["chats_unavailable"] += 1
                    for listed in to_read.values():
                        for row in listed:
                            if not row["has_payload"]:
                                kinds[row["type"]]["not_served"] += 1
                            elif row["needs_map"]:
                                maps["not_served"] += 1
                    logger.warning(f"A chat is no longer served by Telegram ({type(e).__name__}); skipped")
                except Exception as e:
                    summary["errors"] += 1
                    unanswered.update(ids)
                    logger.warning(f"Could not reach a chat ({type(e).__name__}); its rows stay for the next run")
                if entity is not None:
                    for start in range(0, len(ids), DETAILS_BACKFILL_BATCH):
                        batch = ids[start : start + DETAILS_BACKFILL_BATCH]
                        if not first_call:
                            await asyncio.sleep(DETAILS_BACKFILL_PAUSE_SECONDS)
                        first_call = False
                        try:
                            messages = await call_with_flood_retry(self.client.get_messages, entity, ids=batch)
                        except (FloodWaitError, FloodPremiumWaitError) as e:
                            summary["flood_wait_seconds"] = e.seconds
                            unanswered.update(ids[start:])
                            break
                        except Exception as e:
                            # The rows stay on the work list for the next run.
                            summary["errors"] += 1
                            unanswered.update(batch)
                            logger.warning(f"Could not read a batch of messages ({type(e).__name__})")
                            continue
                        # Matched by id, never by position.
                        by_id = {getattr(m, "id", None): m for m in messages or [] if m is not None}
                        for message_id in batch:
                            message = by_id.get(message_id)
                            for row in to_read[message_id]:
                                listed_for_payload = not row["has_payload"]
                                if listed_for_payload:
                                    await self._backfill_payload(chat, row, message, apply, kinds)
                                if row["maps_allowed"] and not summary["flood_wait_seconds"]:
                                    await self._backfill_map(chat, row, message, apply, summary, listed_for_payload)
                        if summary["flood_wait_seconds"]:
                            # A map picture met a FloodWait too long to sleep out:
                            # the batches not read keep their paths.
                            unanswered.update(ids[start + len(batch) :])
                            break

            for row in rows:
                if not row["file_path"] or row["message_id"] in unanswered:
                    continue
                await self._settle_leftover_path(chat, row, media_root, apply, summary)

        if summary["flood_wait_seconds"]:
            logger.warning(
                f"{prefix}Payload backfill stopped after a FloodWait of {summary['flood_wait_seconds']}s; run again later"
            )
        filled = sum(k["filled"] for k in kinds.values())
        not_served = sum(k["not_served"] for k in kinds.values())
        logger.info(
            f"{prefix}Payload backfill done: {filled} filled, {not_served} not served by Telegram, "
            f"{summary['chats_unavailable']} chat(s) unavailable, {summary['paths_cleared']} leftover path(s) "
            f"cleared, {summary['paths_kept']} kept, {summary['errors']} error(s); map pictures: "
            f"{maps['saved']} saved, {maps['not_served']} not served, {maps['no_point']} with no point, "
            f"{maps['deferred']} deferred, {maps['errors']} error(s)"
        )
        return summary

    async def _backfill_payload(self, chat: int, row: dict, message: object | None, apply: bool, kinds: dict) -> None:
        """Add the payload Telegram returned for one listed media row, and count it."""
        media = getattr(message, "media", None) if message is not None else None
        built = extract_extended_media_details(media, seen_at=message_seen_at(message)) if media is not None else None
        if built is None or built[0] != row["type"]:
            kinds[row["type"]]["not_served"] += 1
            return
        key, payload = built
        added = True
        if apply:
            added = await self._add_missing_raw_data_keys(chat, row["message_id"], {key: payload})
        kinds[row["type"]]["filled" if added else "already_present"] += 1
        row["has_payload"] = True

    async def _backfill_map(
        self, chat: int, row: dict, message: object | None, apply: bool, summary: dict, listed_for_payload: bool
    ) -> None:
        """Fetch and store the map picture of one listed location row, and count it.

        Only for a location, a venue or a live location that holds its payload
        now and no picture yet, read back as the same kind. The picture goes on
        the row as its file (``insert_media``), which also takes the place of a
        leftover path. A row read only for its payload that Telegram did not
        serve is already counted there.
        """
        maps = summary["maps"]
        if row["type"] not in MAP_PREVIEW_TYPES or is_map_preview_name(row.get("file_name")) or not row["has_payload"]:
            return
        media = getattr(message, "media", None) if message is not None else None
        built = extract_extended_media_details(media) if media is not None else None
        if built is None or built[0] != row["type"]:
            if not listed_for_payload:
                maps["not_served"] += 1
                await self._mark_map_not_served(chat, row, apply)
            return
        if map_point(media) is None:
            maps["no_point"] += 1
            await self._mark_map_not_served(chat, row, apply)
            return
        attempted = self._map_backfill_attempts
        if attempted >= MAP_PREVIEW_BACKFILL_MAX_PER_RUN:
            maps["deferred"] += 1
            return
        self._map_backfill_attempts = attempted + 1
        if not apply:
            maps["saved"] += 1
            return
        if attempted:
            await asyncio.sleep(DETAILS_BACKFILL_PAUSE_SECONDS)
        result = await self._map_preview(media, chat)
        status = result.get("status")
        if status in ("flood", "paused"):
            summary["flood_wait_seconds"] = result.get("seconds") or 1
            return
        if status in ("not_served", "no_point"):
            maps[status] += 1
            await self._mark_map_not_served(chat, row, apply)
            return
        if status != "saved":
            maps["errors"] += 1
            return
        written = await self.db.insert_media(
            {
                "id": row["media_id"],
                "type": row["type"],
                "message_id": row["message_id"],
                "chat_id": chat,
                "file_name": result["file_name"],
                "file_path": result["file_path"],
                "file_size": result["file_size"],
                "mime_type": result["mime_type"],
                "width": result["width"],
                "height": result["height"],
                "downloaded": True,
                "download_date": utcnow_naive(),
            }
        )
        if written is None:
            maps["errors"] += 1
            return
        maps["saved"] += 1
        row["file_name"] = result["file_name"]
        row["map_saved"] = True

    async def _mark_map_not_served(self, chat: int, row: dict, apply: bool) -> None:
        """Mark a location row Telegram serves no picture for, so later runs do not ask again.

        Only ``skip_reason`` is written on an existing row; a venue or live
        location with no row yet gets a metadata-only row carrying the mark.
        A picture stored later replaces the mark (insert_media).
        """
        if not apply:
            return
        from sqlalchemy import update

        from .db.models import Media as MediaModel

        if row.get("has_row"):
            async with self.db.db_manager.async_session_factory() as session:
                await session.execute(
                    update(MediaModel)
                    .where(MediaModel.id == row["media_id"])
                    .values(skip_reason=MAP_NOT_SERVED_REASON)
                )
                await session.commit()
            return
        await self.db.insert_media(
            {
                "id": row["media_id"],
                "type": row["type"],
                "message_id": row["message_id"],
                "chat_id": chat,
                "downloaded": False,
                "skip_reason": MAP_NOT_SERVED_REASON,
            }
        )
        row["has_row"] = True

    async def _settle_leftover_path(
        self, chat: int, row: dict, media_root: str | None, apply: bool, summary: dict
    ) -> None:
        """Clear or keep one row's leftover file path, recovering a contact from its vCard first."""
        action, contact = self._leftover_path_action(row, media_root)
        if action == "keep":
            summary["paths_kept"] += 1
            return
        if contact is not None:
            if apply and not await self._store_recovered_contact(chat, row["message_id"], contact):
                # The content is in neither raw_data nor anywhere else: the path stays.
                summary["paths_kept"] += 1
                return
            summary["vcards_recovered"] += 1
        if row.get("map_saved"):
            # The map picture took the leftover path's place on the row.
            summary["paths_cleared"] += 1
        elif not apply or await self._clear_metadata_media_path(row["media_id"], row["file_path"]):
            summary["paths_cleared"] += 1

    def _leftover_path_action(self, row: dict, media_root: str | None) -> tuple[str, dict | None]:
        """What to do with a payload row's leftover ``file_path``: ("clear" | "keep", recovered contact).

        Older releases gave a contact row the vCard file Telethon wrote, which
        may be the last copy of a contact Telegram no longer serves. So the
        path is cleared when the payload is kept, when the file is missing,
        empty or a dangling link, or when the vCard has just been read into a
        payload. A non-empty file that does not parse keeps its path. With no
        visible media root every path is kept, and a file counts as missing
        only inside it. Nothing on disk is changed, and nothing read is logged.
        """
        if media_root is None:
            return "keep", None
        if row["has_payload"]:
            return "clear", None
        path = resolve_stored_media_path(row["file_path"], self.config.media_path)
        if path is None:
            return "keep", None
        if _missing_under_root(path, media_root):
            return "clear", None
        if not os.path.isfile(path):
            return "keep", None
        try:
            size = os.path.getsize(path)
        except OSError:
            return "keep", None
        if size == 0:
            return "clear", None
        if row["type"] != "contact" or size > VCARD_MAX_BYTES:
            return "keep", None
        try:
            with open(path, "rb") as handle:
                data = handle.read(VCARD_MAX_BYTES + 1)
        except OSError:
            return "keep", None
        contact = contact_payload_from_vcard(data)
        if contact is None:
            return "keep", None
        return "clear", contact

    async def _store_recovered_contact(self, chat: int, message_id: int, contact: dict) -> bool:
        """Add a contact read from its vCard file; True when the row now holds a ``contact`` key."""
        if await self._add_missing_raw_data_keys(chat, message_id, {"contact": contact}):
            return True
        return await self._raw_data_has_key(chat, message_id, "contact")

    async def _payload_backfill_rows(self, chat_id: int | None) -> dict[int, list[dict]]:
        """The work list of ``backfill-payloads``, grouped by chat, ordered by message id.

        A media row of a ``PAYLOAD_BACKFILL_TYPES`` kind is listed when its
        message's ``raw_data`` lacks the key of the same name, when it still
        carries a ``file_path`` that is not a map picture (a leftover), or when
        it is a location kind whose payload has a point, with no picture yet
        and no ``MAP_NOT_SERVED_REASON`` mark (``needs_map``). A venue or live
        location with no media row at all (none was written for them before)
        is listed for its picture the same way. A row whose ``raw_data`` does
        not parse is left out: nothing may be added to a payload the archive
        cannot read without destroying it. Decided in Python, so SQLite and
        PostgreSQL list the same rows.
        """
        from sqlalchemy import and_, or_, select

        from .db.models import Media as MediaModel
        from .db.models import Message as MessageModel

        join_on = and_(MessageModel.chat_id == MediaModel.chat_id, MessageModel.id == MediaModel.message_id)
        with_rows = (
            select(
                MediaModel.chat_id,
                MediaModel.message_id,
                MediaModel.id,
                MediaModel.type,
                MediaModel.file_path,
                MediaModel.file_name,
                MediaModel.skip_reason,
                MessageModel.raw_data,
            )
            .join(MessageModel, join_on)
            .where(MediaModel.type.in_(PAYLOAD_BACKFILL_TYPES))
            .order_by(MediaModel.chat_id, MediaModel.message_id, MediaModel.id)
        )
        without_rows = (
            select(MessageModel.chat_id, MessageModel.id, MessageModel.raw_data)
            .outerjoin(MediaModel, join_on)
            .where(MediaModel.id.is_(None))
            .where(or_(*(MessageModel.raw_data.like(f'%"{kind}":%') for kind in MAP_PREVIEW_TYPES)))
            .order_by(MessageModel.chat_id, MessageModel.id)
        )
        if chat_id is not None:
            with_rows = with_rows.where(MediaModel.chat_id == chat_id)
            without_rows = without_rows.where(MessageModel.chat_id == chat_id)

        grouped: dict[int, list[dict]] = {}
        async with self.db.db_manager.async_session_factory() as session:
            for chat, message_id, media_id, media_type, file_path, file_name, skip_reason, raw_data in (
                await session.execute(with_rows)
            ):
                raw = _raw_data_dict(raw_data)
                if raw is None:
                    continue
                has_payload = media_type in raw
                has_map = is_map_preview_name(file_name) or is_map_preview_name(file_path)
                leftover = (file_path or None) if not has_map else None
                needs_map = (
                    media_type in MAP_PREVIEW_TYPES
                    and has_payload
                    and not has_map
                    and skip_reason != MAP_NOT_SERVED_REASON
                    and payload_has_point(raw[media_type])
                )
                if has_payload and not leftover and not needs_map:
                    continue
                grouped.setdefault(chat, []).append(
                    {
                        "message_id": message_id,
                        "media_id": media_id,
                        "type": media_type,
                        "file_path": leftover,
                        "file_name": file_name if has_map else None,
                        "has_payload": has_payload,
                        "needs_map": needs_map,
                        "has_row": True,
                    }
                )
            for chat, message_id, raw_data in await session.execute(without_rows):
                raw = _raw_data_dict(raw_data)
                if raw is None:
                    continue
                kind = next((k for k in ("geo_live", "venue", "geo") if isinstance(raw.get(k), dict)), None)
                if kind is None or not payload_has_point(raw[kind]):
                    continue
                grouped.setdefault(chat, []).append(
                    {
                        "message_id": message_id,
                        "media_id": f"{chat}_{message_id}_{kind}",
                        "type": kind,
                        "file_path": None,
                        "file_name": None,
                        "has_payload": True,
                        "needs_map": True,
                        "has_row": False,
                    }
                )
        for rows in grouped.values():
            rows.sort(key=lambda row: row["message_id"])
        return grouped

    async def _add_missing_raw_data_keys(self, chat: int, message_id: int, payload: dict) -> bool:
        """Add each key of ``payload`` the message's ``raw_data`` lacks; True if anything was added.

        The row is locked first, so a writer that stores the same key meanwhile
        wins and this adds nothing. A key the row already holds is never
        replaced, and nothing else on the row (text, dates, reactions, other
        keys) is touched: this is not the upsert. A row whose ``raw_data`` does
        not parse is left as it is.
        """
        if not payload:
            return False
        from sqlalchemy import and_, select

        from .db.models import Message as MessageModel

        async with self.db.db_manager.async_session_factory() as session:
            message = (
                await session.execute(
                    select(MessageModel)
                    .where(and_(MessageModel.chat_id == chat, MessageModel.id == message_id))
                    .with_for_update()
                )
            ).scalar_one_or_none()
            raw = _raw_data_dict(message.raw_data) if message is not None else None
            if raw is None:
                await session.rollback()
                return False
            merged = dict(raw)
            for key, value in payload.items():
                merged.setdefault(key, value)
            if merged == raw:
                await session.rollback()
                return False
            message.raw_data = json.dumps(merged)
            await session.commit()
            return True

    async def _raw_data_has_key(self, chat: int, message_id: int, key: str) -> bool:
        """True when the message exists and its ``raw_data`` parses and holds ``key``."""
        from sqlalchemy import and_, select

        from .db.models import Message as MessageModel

        async with self.db.db_manager.async_session_factory() as session:
            raw_data = (
                await session.execute(
                    select(MessageModel.raw_data).where(and_(MessageModel.chat_id == chat, MessageModel.id == message_id))
                )
            ).scalar_one_or_none()
        raw = _raw_data_dict(raw_data)
        return raw is not None and key in raw

    async def _clear_metadata_media_path(self, media_id: str, file_path: str) -> bool:
        """Clear the leftover file fields of a payload row; True if a row changed.

        Sets ``file_path``, ``file_name`` and ``download_date`` to NULL and
        ``downloaded`` to 0, so the row reads as what it is: a location or a
        contact with no file. Only a metadata-only row that still holds exactly
        ``file_path`` matches, so a map picture stored meanwhile is never
        cleared and a second call changes nothing. Nothing on disk is touched.
        """
        from sqlalchemy import and_, update

        from .db.models import Media as MediaModel

        async with self.db.db_manager.async_session_factory() as session:
            result = await session.execute(
                update(MediaModel)
                .where(
                    and_(
                        MediaModel.id == media_id,
                        MediaModel.type.in_(METADATA_ONLY_MEDIA_TYPES),
                        MediaModel.file_path == file_path,
                    )
                )
                .values(file_path=None, file_name=None, download_date=None, downloaded=0)
            )
            await session.commit()
            return (result.rowcount or 0) > 0

    async def _sync_pinned_messages(self, chat_id: int, entity) -> None:
        """
        Sync pinned messages for a chat.

        Fetches all currently pinned messages from Telegram using the
        InputMessagesFilterPinned filter and updates the is_pinned field
        in the database.

        This ensures pinned status is always up-to-date after each backup,
        catching both newly pinned and unpinned messages.

        Args:
            chat_id: Chat ID (marked format)
            entity: Telegram entity
        """
        try:
            from telethon.tl.types import InputMessagesFilterPinned

            # Fetch all pinned messages from Telegram (up to 100)
            pinned_messages = await call_with_flood_retry(self.client.get_messages, entity, filter=InputMessagesFilterPinned(), limit=100)

            if pinned_messages:
                pinned_ids = [msg.id for msg in pinned_messages]
                await self.db.sync_pinned_messages(chat_id, pinned_ids)
                logger.debug(f"  → Synced {len(pinned_ids)} pinned messages")
            else:
                # No pinned messages - clear any existing
                await self.db.sync_pinned_messages(chat_id, [])

        except Exception as e:
            # Don't fail the backup if pinned sync fails
            logger.debug(f"  → Could not sync pinned messages: {e}")

    async def _backup_forum_topics(self, chat_id: int, entity) -> int:
        """
        Fetch and store forum topics for a forum-enabled chat.

        Uses message metadata to infer topics when GetForumTopicsRequest
        is not available in the current Telethon version.

        Args:
            chat_id: Chat ID (marked format)
            entity: Telegram entity

        Returns:
            Number of topics found
        """
        try:
            # Try using GetForumTopicsRequest via raw API
            # Note: In Telethon 1.42+, this is in messages, not channels
            from telethon.tl.functions.messages import GetForumTopicsRequest

            # Defined before the try so a partial result survives a mid-pagination failure.
            topics_count = 0

            try:
                input_channel = await with_call_timeout(
                    self.client.get_input_entity(entity), TELEGRAM_CALL_TIMEOUT_SECONDS
                )
                # offset_date must be a proper date object, not int 0
                from datetime import datetime as dt

                # Paginate through all topics. Each page is wrapped in
                # call_with_flood_retry so a FloodWait on a large forum doesn't
                # abort the fetch (issue #200). Telethon invokes a request via
                # ``self.client(request)``, so pass self.client as the func and
                # the request object as its sole positional argument.
                seen_count = 0  # every topic the server returned (pre-skip), for pagination
                offset_date = dt(1970, 1, 1)
                offset_id = 0
                offset_topic = 0
                total_count = None
                max_pages = 50  # defensive cap to avoid an unbounded loop
                for _ in range(max_pages):
                    result = await call_with_flood_retry(
                        self.client,
                        GetForumTopicsRequest(
                            peer=input_channel,
                            offset_date=offset_date,
                            offset_id=offset_id,
                            offset_topic=offset_topic,
                            limit=100,
                        ),
                    )

                    if total_count is None:
                        raw_count = getattr(result, "count", 0)
                        total_count = raw_count if isinstance(raw_count, int) else 0

                    page_topics = result.topics
                    if not page_topics:
                        break
                    seen_count += len(page_topics)

                    # Build a message-id → date map for this page so we can
                    # advance offset_date from the last topic's top message.
                    msg_dates = {m.id: m.date for m in getattr(result, "messages", []) if getattr(m, "date", None)}

                    # Resolve custom emoji IDs to unicode emojis for this page
                    emoji_map = {}
                    emoji_ids = [t.icon_emoji_id for t in page_topics if getattr(t, "icon_emoji_id", None)]
                    if emoji_ids:
                        try:
                            from telethon.tl.functions.messages import GetCustomEmojiDocumentsRequest

                            docs = await call_with_flood_retry(
                                self.client, GetCustomEmojiDocumentsRequest(document_id=emoji_ids)
                            )
                            for doc in docs:
                                for attr in getattr(doc, "attributes", None) or ():
                                    if hasattr(attr, "alt") and attr.alt:
                                        emoji_map[doc.id] = attr.alt
                                        break
                            logger.info(f"  → Resolved {len(emoji_map)} topic emojis")
                        except Exception as e:
                            logger.warning(f"  → Could not resolve topic emojis: {e}")

                    for topic in page_topics:
                        # Deleted topics (forumTopicDeleted) only carry an id, no
                        # title — skip them so we don't store empty placeholders.
                        topic_title = getattr(topic, "title", None)
                        if not topic_title:
                            continue
                        emoji_id = getattr(topic, "icon_emoji_id", None)
                        topic_data = {
                            "id": topic.id,
                            "chat_id": chat_id,
                            "title": topic_title,
                            "icon_color": getattr(topic, "icon_color", None),
                            "icon_emoji_id": emoji_id,
                            "icon_emoji": emoji_map.get(emoji_id) if emoji_id else None,
                            "is_closed": 1 if getattr(topic, "closed", False) else 0,
                            "is_pinned": 1 if getattr(topic, "pinned", False) else 0,
                            "is_hidden": 1 if getattr(topic, "hidden", False) else 0,
                            "date": getattr(topic, "date", None),
                        }
                        if self.config.should_skip_topic(chat_id, topic.id):
                            logger.debug("  → Skipping excluded topic")
                            continue
                        await self.db.upsert_forum_topic(topic_data)
                        topics_count += 1

                    # Advance offsets from the LAST topic of this page. offset_topic is
                    # the load-bearing cursor (always advances monotonically); anchor the
                    # message-based offsets on the last topic that actually has a
                    # top_message, since a trailing forumTopicDeleted carries only an id.
                    last_topic = page_topics[-1]
                    offset_topic = last_topic.id
                    anchor = next((t for t in reversed(page_topics) if getattr(t, "top_message", 0)), last_topic)
                    offset_id = getattr(anchor, "top_message", 0) or 0
                    offset_date = msg_dates.get(offset_id) or getattr(anchor, "date", None) or offset_date

                    # Stop once we've seen every topic the server reported.
                    # seen_count is pre-skip so it matches result.count even when
                    # some topics are excluded or deleted.
                    if total_count and seen_count >= total_count:
                        break

                if total_count and seen_count < total_count:
                    logger.warning(
                        f"  → Forum topic pagination hit the {max_pages}-page cap; "
                        f"fetched {seen_count} of {total_count} topics"
                    )
                logger.info(f"  → Backed up {topics_count} forum topics via API")
                return topics_count

            except Exception as e:
                # If earlier pages already succeeded, keep them rather than falling
                # through to per-topic message inference (which issues many more API
                # calls — bad right after a FloodWait). The end-of-run backstop / next
                # run continues from here.
                if topics_count > 0:
                    logger.warning(
                        f"GetForumTopicsRequest failed mid-pagination ({e.__class__.__name__}: {e}); "
                        f"keeping {topics_count} topics fetched so far"
                    )
                    return topics_count
                logger.warning(
                    f"GetForumTopicsRequest failed ({e.__class__.__name__}: {e}), falling back to message inference"
                )
                # Fall through to inference method
        except ImportError:
            logger.warning("GetForumTopicsRequest not available in this Telethon version, using message inference")

        # Fallback: Infer topics from message reply_to_top_id values
        # This finds unique topic IDs and uses the topic's first message as metadata
        try:
            from sqlalchemy import distinct, select

            from .db.models import Message as MessageModel

            async with self.db.db_manager.async_session_factory() as session:
                # Get unique reply_to_top_id values for this chat
                stmt = (
                    select(distinct(MessageModel.reply_to_top_id))
                    .where(MessageModel.chat_id == chat_id)
                    .where(MessageModel.reply_to_top_id.isnot(None))
                )
                result = await session.execute(stmt)
                topic_ids = [row[0] for row in result]

            topics_count = 0
            for topic_id in topic_ids:
                # Try to get the topic's first message for metadata
                try:
                    msgs = await call_with_flood_retry(self.client.get_messages, entity, ids=[topic_id])
                    if msgs and msgs[0]:
                        msg = msgs[0]
                        topic_data = {
                            "id": topic_id,
                            "chat_id": chat_id,
                            "title": msg.text[:100] if msg.text else f"Topic {topic_id}",
                            "date": msg.date,
                        }
                        await self.db.upsert_forum_topic(topic_data)
                        topics_count += 1
                except Exception as e:
                    logger.debug(f"Could not fetch topic {topic_id} metadata: {e}")

            if topics_count > 0:
                logger.info(f"  → Inferred {topics_count} forum topics from messages")
            return topics_count

        except Exception as e:
            logger.warning(f"  → Failed to infer forum topics: {e}")
            return 0

    def _resolve_peer_ids(self, peers, own_id: int | None = None) -> set[int]:
        """Resolve a DialogFilter peer list (InputPeer objects) to marked chat ids.

        ``own_id`` maps ``InputPeerSelf`` (how a pinned Saved Messages chat is
        stored) to the account's own user id, which get_peer_id cannot resolve.
        """
        ids: set[int] = set()
        for peer in peers or []:
            if own_id is not None and isinstance(peer, InputPeerSelf):
                ids.add(own_id)
                continue
            try:
                ids.add(self._get_marked_id(peer))
            except Exception:
                # Some peers might not be resolvable via get_peer_id; fall back to
                # the raw id fields with the standard marked-id conventions.
                if hasattr(peer, "user_id"):
                    ids.add(peer.user_id)
                elif hasattr(peer, "chat_id"):
                    ids.add(-peer.chat_id)
                elif hasattr(peer, "channel_id"):
                    ids.add(-1000000000000 - peer.channel_id)
        return ids

    def _folder_rules_from_filter(self, f, own_id: int | None = None) -> FolderRules:
        """Build resolver rules from a DialogFilter / DialogFilterChatlist.

        Chatlist (shareable) folders carry no flags or exclude_peers; getattr
        defaults keep them as a pure pinned+include allowlist.
        """
        return FolderRules(
            pinned_ids=frozenset(self._resolve_peer_ids(getattr(f, "pinned_peers", []), own_id)),
            include_ids=frozenset(self._resolve_peer_ids(getattr(f, "include_peers", []), own_id)),
            exclude_ids=frozenset(self._resolve_peer_ids(getattr(f, "exclude_peers", []), own_id)),
            contacts=bool(getattr(f, "contacts", False)),
            non_contacts=bool(getattr(f, "non_contacts", False)),
            groups=bool(getattr(f, "groups", False)),
            broadcasts=bool(getattr(f, "broadcasts", False)),
            bots=bool(getattr(f, "bots", False)),
            exclude_muted=bool(getattr(f, "exclude_muted", False)),
            exclude_read=bool(getattr(f, "exclude_read", False)),
            exclude_archived=bool(getattr(f, "exclude_archived", False)),
        )

    async def _get_contact_ids(self) -> set[int]:
        """Fetch the account's contact user ids (for contacts/non_contacts flags).

        Returns an empty set on failure — folders relying on those flags simply
        fall back to their explicit peers rather than aborting the backup.
        """
        try:
            from telethon.tl.functions.contacts import GetContactsRequest

            result = await call_with_flood_retry(self.client, GetContactsRequest(hash=0))
            return {u.id for u in getattr(result, "users", [])}
        except Exception as e:
            logger.warning(f"Could not fetch contacts for folder resolution: {e}")
            return set()

    async def _get_own_id(self) -> int | None:
        """Return the account's own user id (for resolving self/Saved Messages)."""
        try:
            me = await call_with_flood_retry(self.client.get_me)
            return me.id if me is not None else None
        except Exception as e:
            logger.warning(f"Could not resolve own id for folder resolution: {e}")
            return None

    async def _sync_folder_include_filters(self, own_id: int | None = None) -> None:
        """Refresh the live folder-membership snapshot behind *_INCLUDE_FOLDER_IDS.

        Runs once near the start of every backup_all() cycle, before the dialog
        filtering pass that decides what gets backed up, so a chat someone drops
        into a configured folder in the Telegram app shows up in the archive
        starting the very next scheduled run -- no config edit or restart needed.

        No-ops (skips the API call) in whitelist mode, which ignores folder ids,
        and when no *_INCLUDE_FOLDER_IDS var is set, so a deployment not using
        this feature sees no extra traffic.

        Deliberately independent of _backup_folders(): that method runs near the
        END of backup_all (after the dialog loop, for viewer display/metadata
        persistence only) and only persists membership for chats already
        archived -- too late, and too narrow, to drive this run's own filtering
        decisions. The extra GetDialogFiltersRequest call this duplicates is the
        accepted cost of keeping the two features decoupled.

        Only a folder's EXPLICIT (pinned + include) peers drive inclusion here
        (see folder_utils.FolderPeers) -- category-flag membership is not
        evaluated, because this runs before backup_all's own dialog fetch, so
        no chat's type/contact facts are on hand yet. An alternative not taken
        for this port: move this call to after the dialog fetch and reuse
        _folder_rules_from_filter() + resolve_folder_member_ids() +
        _get_contact_ids() (the same machinery _backup_folders() already uses)
        against the fetched entities, which would give full flag support at
        the cost of coupling this method to backup_all's dialog-fetch order.
        """
        if self.config.whitelist_mode or not self.config.has_folder_include_filters:
            return
        try:
            from telethon.tl.functions.messages import GetDialogFiltersRequest
            from telethon.tl.types import DialogFilter, DialogFilterChatlist

            # backup_all passes the id it already resolved, so a pinned Saved
            # Messages entry does not depend on a second get_me succeeding.
            if own_id is None:
                own_id = await self._get_own_id()
            result = await with_call_timeout(self.client(GetDialogFiltersRequest()), TELEGRAM_CALL_TIMEOUT_SECONDS)
            raw_filters = result.filters if hasattr(result, "filters") else result

            # _resolve_peer_ids (not a bare get_peer_id loop) so a pinned Saved
            # Messages entry (InputPeerSelf) resolves to own_id instead of
            # raising and dropping the whole folder's ids. DialogFilterChatlist
            # (shared/shareable folders) is accepted alongside DialogFilter for
            # the same reason _folder_rules_from_filter/_backup_folders() do --
            # it carries the same pinned_peers/include_peers fields, no flags.
            folders = [
                FolderPeers(
                    folder_id=f.id,
                    peer_ids=frozenset(self._resolve_peer_ids((*f.pinned_peers, *f.include_peers), own_id)),
                )
                for f in raw_filters
                if isinstance(f, (DialogFilter, DialogFilterChatlist))
            ]

            self.config.update_folder_resolved_chat_ids(
                global_ids=resolve_include_folder_chat_ids(folders, self.config.global_include_folder_ids),
                private_ids=resolve_include_folder_chat_ids(folders, self.config.private_include_folder_ids),
                group_ids=resolve_include_folder_chat_ids(folders, self.config.groups_include_folder_ids),
                channel_ids=resolve_include_folder_chat_ids(folders, self.config.channels_include_folder_ids),
            )

            configured = (
                self.config.global_include_folder_ids
                | self.config.private_include_folder_ids
                | self.config.groups_include_folder_ids
                | self.config.channels_include_folder_ids
            )
            missing = configured - {folder.folder_id for folder in folders}
            if missing:
                # Count only (no folder titles -- PII rule). The filters stay
                # allow-lists, so a mistyped or deleted folder admits nothing
                # extra; say so instead of letting a chat type go quiet.
                logger.warning(
                    f"{len(missing)} configured include folder id(s) are not among this account's Telegram "
                    "folders; no chats are admitted through them"
                )
            # A configured folder that exists but resolved to zero explicit
            # (pinned/included) peers is the flag-only-folder trap: only
            # explicit membership drives *_INCLUDE_FOLDER_IDS (see the class
            # docstring above), so a folder built purely from category-flag
            # toggles (e.g. "all groups") silently admits nothing. Warn about
            # it the same way as a missing folder id, rather than leaving the
            # operator with only a debug line to explain an empty include set.
            empty_peer_folder_ids = {folder.folder_id for folder in folders if not folder.peer_ids}
            empty_configured = configured & empty_peer_folder_ids
            if empty_configured:
                logger.warning(
                    f"{len(empty_configured)} configured include folder id(s) have no explicit "
                    "(pinned/included) chats; category-flag-only folders admit nothing through "
                    "*_INCLUDE_FOLDER_IDS"
                )
            logger.debug(f"Resolved {len(folders)} Telegram folder(s) for *_INCLUDE_FOLDER_IDS filtering")
        except Exception as e:
            # Best-effort: the config keeps its last successful refresh (none
            # yet means the folder filters admit nothing extra), and a
            # folder-list hiccup never aborts the run.
            logger.warning(
                f"Could not refresh folder-based include filters this cycle, keeping the last resolved "
                f"membership: {e}"
            )

    async def _backup_folders(self) -> int:
        """
        Fetch and store user's Telegram chat folders (dialog filters).

        Resolves each folder's FULL effective membership against the chats we've
        archived — explicit pinned/include peers minus exclude peers, plus the
        category flags (contacts/non_contacts/groups/broadcasts/bots), not only
        include_peers — so folders defined by pins or flags aren't left empty.

        Returns:
            Number of folders backed up
        """
        try:
            from telethon.tl.functions.messages import GetDialogFiltersRequest

            result = await with_call_timeout(self.client(GetDialogFiltersRequest()), TELEGRAM_CALL_TIMEOUT_SECONDS)

            # result might be a list directly or have a .filters attribute
            filters = result.filters if hasattr(result, "filters") else result

            # The archived-chat snapshot and contacts are fetched at most once per
            # run, lazily, and reused across folders — an account with only the
            # default "All" filter pays for neither.
            resolution_chats: list[FolderChat] | None = None
            contact_ids: set[int] | None = None
            own_id = await self._get_own_id()

            folder_count = 0
            active_folder_ids = []

            for idx, f in enumerate(filters):
                # Skip the default "All" filter
                if not hasattr(f, "id") or not hasattr(f, "title"):
                    continue

                folder_id = f.id
                # Handle title - might be string or TextWithEntities
                title = f.title
                if hasattr(title, "text"):
                    title = title.text
                title = str(title)

                active_folder_ids.append(folder_id)

                folder_data = {
                    "id": folder_id,
                    "title": title,
                    "emoticon": getattr(f, "emoticon", None),
                    "sort_order": idx,
                }
                await self.db.upsert_chat_folder(folder_data)

                if resolution_chats is None:
                    resolution_chats = [
                        FolderChat(id=r["id"], type=r["type"], is_bot=r["is_bot"], is_archived=r["is_archived"])
                        for r in await self.db.get_chats_for_folder_resolution()
                    ]

                rules = self._folder_rules_from_filter(f, own_id)
                if (rules.contacts or rules.non_contacts) and contact_ids is None:
                    contact_ids = await self._get_contact_ids()
                    # Saved Messages (self) counts as a contact, matching Telegram.
                    if own_id is not None:
                        contact_ids.add(own_id)

                member_ids = resolve_folder_member_ids(rules, resolution_chats, contact_ids or set())
                # Always sync (even to an empty set) so a folder that lost all its
                # archived chats is emptied rather than keeping stale members.
                await self.db.sync_folder_members(folder_id, list(member_ids))

                folder_count += 1
                logger.debug(f"  → Folder '{title}' (ID: {folder_id}): {len(member_ids)} chats")

            # Remove folders that no longer exist
            await self.db.cleanup_stale_folders(active_folder_ids)

            if folder_count > 0:
                logger.info(f"Backed up {folder_count} chat folders")
            return folder_count

        except Exception as e:
            logger.warning(f"Failed to backup chat folders: {e}")
            return 0


async def run_backup(
    config: Config,
    client: TelegramClient | None = None,
    connection: TelegramConnection | None = None,
):
    """
    Run a single backup operation.

    Args:
        config: Configuration object
        client: Optional existing TelegramClient to use (for shared connection).
               If provided, the backup will use this client instead of creating
               its own, avoiding session file lock conflicts.
        connection: Optional TelegramConnection for mid-run reconnect healing.
    """
    backup = await TelegramBackup.create(config, client=client, connection=connection)
    try:
        await backup.connect()
        await backup.backup_all()

        # One-time repair of media files corrupted by the pre-7.11.3 finalize bug (#175).
        # Idempotent: streams media in bounded batches and only renames files whose
        # on-disk name lost its extension; a clean archive is a fast no-op.
        from .repair_media_extensions import repair_media_extensions

        await repair_media_extensions(config.media_path, backup.db)
    finally:
        await backup.disconnect()
        await backup.db.close()


async def run_fill_gaps(
    config: Config,
    client: TelegramClient | None = None,
    chat_id: int | None = None,
    connection: TelegramConnection | None = None,
    force: bool = False,
) -> dict:
    """Run gap-fill operation.

    Args:
        config: Configuration object.
        client: Optional shared TelegramClient.
        chat_id: If provided, fill gaps only for this chat.
        connection: Optional TelegramConnection for mid-run reconnect healing.
        force: Re-check gaps already recorded as empty.
    """
    backup = await TelegramBackup.create(config, client=client, connection=connection)
    try:
        await backup.connect()
        return await backup._fill_gaps(chat_id=chat_id, force=force)
    finally:
        await backup.disconnect()
        await backup.db.close()


def _raw_data_dict(raw_data: object) -> dict | None:
    """A message's ``raw_data`` as a dict: {} when empty, None when it does not parse as an object."""
    if raw_data is None or raw_data == "":
        return {}
    if isinstance(raw_data, dict):
        return raw_data
    try:
        parsed = json.loads(raw_data)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _missing_under_root(path: str, media_root: str) -> bool:
    """True when ``path`` is missing (or a dangling link) inside a visible media root.

    Only a definite "no such file" counts: a permission error or a path
    component that is not a directory says nothing about the file. The parent
    directory must exist and lie under the media root, so a path from another
    mount, or under a directory that is gone, is never read as missing.
    """
    try:
        # stat() follows links: FileNotFoundError for a missing file and for a dangling link.
        os.stat(path)
        return False
    except FileNotFoundError:
        pass
    except OSError:
        return False
    parent = os.path.dirname(path)
    try:
        if not os.path.isdir(parent):
            return False
        real_parent = os.path.realpath(parent)
        return os.path.commonpath([real_parent, media_root]) == media_root
    except OSError, ValueError:
        return False


def _empty_payload_backfill_summary() -> dict:
    return {
        "kinds": {kind: {"filled": 0, "already_present": 0, "not_served": 0} for kind in PAYLOAD_BACKFILL_TYPES},
        "maps": {"saved": 0, "not_served": 0, "no_point": 0, "deferred": 0, "errors": 0},
        "chats_scanned": 0,
        "chats_unavailable": 0,
        "paths_cleared": 0,
        "paths_kept": 0,
        "vcards_recovered": 0,
        "errors": 0,
        "flood_wait_seconds": 0,
    }


async def run_backfill_payloads(
    config: Config,
    chat_id: int | None = None,
    apply: bool = False,
    client: TelegramClient | None = None,
) -> dict:
    """Run the explicit location and contact backfill (``backfill-payloads``): connect, backfill, tear down."""
    backup = await TelegramBackup.create(config, client=client)
    try:
        await backup.connect()
        return await backup.backfill_payloads(chat_id=chat_id, apply=apply)
    finally:
        await backup.disconnect()
        await backup.db.close()


def _empty_details_backfill_summary() -> dict:
    return {
        "edits": {"hidden": 0, "shown": 0, "date_changed": 0, "already_filled": 0, "not_served": 0},
        "chats_scanned": 0,
        "chats_unavailable": 0,
        "errors": 0,
        "flood_wait_seconds": 0,
    }


async def run_backfill_details(
    config: Config,
    chat_id: int | None = None,
    apply: bool = False,
    client: TelegramClient | None = None,
) -> dict:
    """Run the explicit edit-flag backfill (``backfill-details``): connect, backfill, tear down."""
    backup = await TelegramBackup.create(config, client=client)
    try:
        await backup.connect()
        return await backup.backfill_details(chat_id=chat_id, apply=apply)
    finally:
        await backup.disconnect()
        await backup.db.close()


def main():
    """Main entry point for CLI."""
    import asyncio

    from .config import Config, setup_logging

    config = Config()
    setup_logging(config)

    return asyncio.run(run_backup(config))


if __name__ == "__main__":
    # Test backup
    main()
