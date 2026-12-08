"""
Configuration management for Telegram Backup Automation.
Loads and validates settings from environment variables.
"""

import logging
import mimetypes
import os
import platform
import re
import sys
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

from . import __version__

# Load environment variables from .env file if it exists
load_dotenv()

logger = logging.getLogger(__name__)


def _parse_bool(value: str | None, default: bool = False) -> bool:
    """Parse a boolean-like environment variable value."""
    if value is None or value == "":
        return default

    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False

    raise ValueError(f"Invalid boolean value: {value}")


# Valid DOWNLOAD_MEDIA_TYPES tokens: every value BackupMediaMixin._get_media_type
# (and TelegramListener._get_media_type, kept in lockstep with it) can return
# that has a downloadable file behind it. "contact"/"geo"/"poll" are the only
# other values those classifiers return, and they are metadata-only (no file),
# so a download whitelist has no opinion on them -- see media_download_allowed
# in backup_media.py.
_VALID_MEDIA_TYPES = frozenset({"photo", "video", "animation", "voice", "audio", "sticker", "document"})

# A full ``type/subtype``, the only form DOWNLOAD_DOCUMENT_MIME_TYPES accepts.
# Deliberately rejects a wildcard (``image/*``) and a bare extension (``pdf``):
# the whitelist compares by exact string, so neither is a narrower filter --
# both are filters that match nothing.
_MIME_TYPE_RE = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*")


def _normalize_mime_type(value: str) -> str:
    """``type/subtype``, lowercased, with any ``; charset=...`` parameter removed.

    A document's ``mime_type`` is the verbatim string the uploading client
    sent, so it can carry parameters. The whitelist compares by exact string,
    so one parameter would otherwise defeat a configured match.
    """
    return value.split(";", 1)[0].strip().lower()


def sync_deletions_edits_window(config) -> float:
    """SYNC_DELETIONS_EDITS_DAYS of ``config``, or 0 when it holds no usable number.

    0 means the sync re-reads every stored message. Test doubles built on
    MagicMock answer any attribute with a mock, which must read as 0. A window
    reaching back past year 1 covers every message anyway and would overflow
    ``now - timedelta(days=...)``, so it reads as 0 too.
    """
    days = getattr(config, "sync_deletions_edits_days", 0)
    if isinstance(days, bool) or not isinstance(days, (int, float)) or days != days:  # days != days: NaN
        return 0.0
    days = max(0.0, float(days))
    if days >= (datetime.now(UTC).replace(tzinfo=None) - datetime.min).days:
        return 0.0
    return days


def sync_deletions_edits_older_budget(config) -> int:
    """How many older messages the rotating full pass re-checks per run, or 0 when off.

    SYNC_DELETIONS_EDITS_OLDER_PER_RUN only means something with
    SYNC_DELETIONS_EDITS on and SYNC_DELETIONS_EDITS_DAYS above 0: with no window
    every run already re-reads every message. Test doubles built on MagicMock
    answer any attribute with a mock, which must read as 0, so a mock config
    keeps today's behaviour.
    """
    if getattr(config, "sync_deletions_edits", False) is not True:
        return 0
    if sync_deletions_edits_window(config) <= 0:
        return 0
    budget = getattr(config, "sync_deletions_edits_older_per_run", 0)
    if isinstance(budget, bool) or not isinstance(budget, int):
        return 0
    return max(0, budget)


def build_telegram_proxy_from_env() -> dict | None:
    """Build Telethon proxy configuration from environment variables."""
    proxy_type = os.getenv("TELEGRAM_PROXY_TYPE", "").strip().lower()
    proxy_addr = os.getenv("TELEGRAM_PROXY_ADDR", "").strip()
    proxy_port = os.getenv("TELEGRAM_PROXY_PORT", "").strip()
    proxy_username = os.getenv("TELEGRAM_PROXY_USERNAME", "").strip()
    proxy_password = os.getenv("TELEGRAM_PROXY_PASSWORD", "").strip()
    proxy_secret = os.getenv("TELEGRAM_PROXY_SECRET", "").strip()
    proxy_rdns = os.getenv("TELEGRAM_PROXY_RDNS")

    has_proxy_config = any(
        [proxy_type, proxy_addr, proxy_port, proxy_username, proxy_password, proxy_secret, proxy_rdns]
    )
    if not has_proxy_config:
        return None

    missing_fields = []
    if not proxy_type:
        missing_fields.append("TELEGRAM_PROXY_TYPE")
    if not proxy_addr:
        missing_fields.append("TELEGRAM_PROXY_ADDR")
    if not proxy_port:
        missing_fields.append("TELEGRAM_PROXY_PORT")
    if missing_fields:
        missing = ", ".join(missing_fields)
        raise ValueError(f"Telegram proxy configuration is incomplete. Missing required settings: {missing}")

    if proxy_type not in {"socks5", "mtproxy"}:
        raise ValueError("TELEGRAM_PROXY_TYPE must be 'socks5' or 'mtproxy'")

    try:
        parsed_port = int(proxy_port)
    except ValueError as e:
        raise ValueError(f"TELEGRAM_PROXY_PORT must be a valid integer: {e}") from e

    if not 1 <= parsed_port <= 65535:
        raise ValueError(f"TELEGRAM_PROXY_PORT must be between 1 and 65535, got {parsed_port}")

    try:
        parsed_rdns = _parse_bool(proxy_rdns, default=False)
    except ValueError as e:
        raise ValueError(f"TELEGRAM_PROXY_RDNS must be a boolean value: {e}") from e

    if proxy_type == "mtproxy":
        if not proxy_secret:
            raise ValueError("TELEGRAM_PROXY_SECRET is required for MTProxy")
        if proxy_username or proxy_password:
            raise ValueError("TELEGRAM_PROXY_USERNAME and TELEGRAM_PROXY_PASSWORD are invalid for MTProxy")
        if parsed_rdns:
            raise ValueError("TELEGRAM_PROXY_RDNS must be false for MTProxy")
        # Telethon accepts more forms than it handles: it drops the domain of a
        # FakeTLS ``ee`` secret, keeps an uppercase ``DD`` as key bytes, and
        # fails only at connect for anything that is not 16 bytes. Check the
        # format here, never echoing the value, and keep the bare 16-byte key.
        secret = proxy_secret.lower()
        if len(secret) > 32 and secret.startswith("ee"):
            raise ValueError("TELEGRAM_PROXY_SECRET: FakeTLS (ee) secrets are not supported")
        if not re.fullmatch(r"(dd)?[0-9a-f]{32}", secret):
            raise ValueError("TELEGRAM_PROXY_SECRET must be 32 hexadecimal characters, optionally prefixed with dd")
        return {"proxy_type": "mtproxy", "addr": proxy_addr, "port": parsed_port, "secret": secret[-32:]}

    if proxy_secret:
        raise ValueError("TELEGRAM_PROXY_SECRET is invalid for SOCKS5")

    if bool(proxy_username) != bool(proxy_password):
        raise ValueError(
            "TELEGRAM_PROXY_USERNAME and TELEGRAM_PROXY_PASSWORD must both be set together for SOCKS5 auth"
        )

    proxy = {
        "proxy_type": proxy_type,
        "addr": proxy_addr,
        "port": parsed_port,
        "rdns": parsed_rdns,
    }
    if proxy_username:
        proxy["username"] = proxy_username
    if proxy_password:
        proxy["password"] = proxy_password

    return proxy


def _telegram_proxy_client_kwargs(proxy: dict | None) -> dict:
    """Translate the validated proxy into Telethon client kwargs."""
    if proxy is None:
        return {}
    if proxy["proxy_type"] == "mtproxy":
        from telethon.network.connection.tcpmtproxy import ConnectionTcpMTProxyRandomizedIntermediate

        # Telethon strips a leading "dd" or "ee" before decoding. The fixed "dd"
        # makes it strip exactly that, so a key whose own first byte is dd or
        # ee keeps all 16 bytes; the codec is already randomized intermediate.
        return {
            "connection": ConnectionTcpMTProxyRandomizedIntermediate,
            "proxy": (proxy["addr"], proxy["port"], "dd" + proxy["secret"]),
        }
    return {"proxy": dict(proxy)}


# The name this app shows under Telegram's Settings > Devices. Without it Telethon
# reports a generic "PC 64bit", indistinguishable from any other client. Telethon
# sends these in initConnection on every connect, so an existing login only gets
# relabelled; it never needs a new login. TELEGRAM_DEVICE_MODEL overrides the name.
DEFAULT_TELEGRAM_DEVICE_MODEL = "Telegram Archive"


def telegram_device_model_from_env() -> str:
    """TELEGRAM_DEVICE_MODEL, or the default when it is unset or blank."""
    return os.getenv("TELEGRAM_DEVICE_MODEL", "").strip() or DEFAULT_TELEGRAM_DEVICE_MODEL


def telegram_system_version() -> str:
    """The running OS as "<system> <release>", the release cut at its first "-".

    Telethon trims its own default the same way ("6.8.0-45-generic" -> "6.8.0").
    Never blank: platform returns empty strings when it cannot tell.
    """
    release = re.sub(r"-.+", "", platform.release())
    return f"{platform.system()} {release}".strip() or "Unknown"


def telegram_device_kwargs(device_model: str) -> dict:
    """Device identity Telethon sends in initConnection on every connect."""
    return {
        "device_model": device_model,
        "system_version": telegram_system_version(),
        "app_version": __version__,
        "lang_code": "en",
        "system_lang_code": "en",
    }


def build_telegram_client_kwargs() -> dict:
    """Build common Telethon client keyword arguments from environment configuration."""
    # FLOOD_SLEEP_THRESHOLD: waits up to this many seconds are auto-slept by
    # Telethon (resilient); longer waits raise FloodWaitError (visible, handled
    # by call_with_flood_retry / iter_messages_with_flood_retry). Default 60
    # matches Telethon's own default so routine ~30s GetDialogs waits don't
    # abort scheduled backups. Set 0 to make every wait visible.
    try:
        threshold = int(os.getenv("FLOOD_SLEEP_THRESHOLD", "60"))
    except ValueError:
        threshold = 60
    kwargs: dict = {"flood_sleep_threshold": threshold, **telegram_device_kwargs(telegram_device_model_from_env())}
    kwargs.update(_telegram_proxy_client_kwargs(build_telegram_proxy_from_env()))
    return kwargs


class Config:
    """Configuration settings loaded from environment variables."""

    def __init__(self):
        """Initialize configuration from environment variables."""
        # Telegram API credentials (optional for viewer, required for backup)
        self.api_id = int(os.getenv("TELEGRAM_API_ID")) if os.getenv("TELEGRAM_API_ID") else None
        self.api_hash = os.getenv("TELEGRAM_API_HASH")
        self.phone = os.getenv("TELEGRAM_PHONE")

        # Backup schedule (cron format)
        self.schedule = os.getenv("SCHEDULE", "0 */6 * * *")

        # Backup options
        self.backup_path = os.path.abspath(os.getenv("BACKUP_PATH", "/data/backups"))
        self.download_media = os.getenv("DOWNLOAD_MEDIA", "true").lower() == "true"
        self.max_media_size_mb = int(os.getenv("MAX_MEDIA_SIZE_MB", "100"))

        # =====================================================================
        # MEDIA TYPE / DOCUMENT MIME DOWNLOAD FILTERS (opt-in, default OFF)
        # =====================================================================
        # DOWNLOAD_MEDIA_TYPES: comma-separated allow-list of the types
        # BackupMediaMixin._get_media_type classifies (photo, video, animation,
        # voice, audio, sticker, document). Empty/unset means "download every
        # type" -- byte-for-byte the same behaviour as before this setting
        # existed. A type left out of the list is not silently lost: the
        # message and a metadata-only media row (type, size) are still
        # recorded, exactly like an over-size file today, so the viewer still
        # shows that media existed. Only the bytes stay on Telegram.
        self.download_media_types = {
            part.strip().lower() for part in os.environ.get("DOWNLOAD_MEDIA_TYPES", "").split(",") if part.strip()
        }
        self._validate_media_types()
        # DOWNLOAD_DOCUMENT_MIME_TYPES: narrows the "document" type further to
        # specific MIME types (exact "type/subtype" match, case-insensitive),
        # or a filename extension derived from the configured MIMEs for
        # mislabeled files (e.g. application/octet-stream carrying a .pdf
        # name). Empty/unset means "download every document allowed by
        # DOWNLOAD_MEDIA_TYPES".
        _raw_document_mime_types = [
            part.strip() for part in os.environ.get("DOWNLOAD_DOCUMENT_MIME_TYPES", "").split(",") if part.strip()
        ]
        self._validate_document_mime_types(_raw_document_mime_types)
        self.download_document_mime_types = {_normalize_mime_type(raw) for raw in _raw_document_mime_types}
        # mimetypes reads the HOST's MIME database, which may not know every
        # configured type, silently losing the extension fallback above for
        # it. Compute once and say which types lost it, rather than leaving
        # the operator to guess why a mislabeled file stopped passing.
        _extensions_by_mime = {mime: mimetypes.guess_all_extensions(mime) for mime in self.download_document_mime_types}
        self.download_document_mime_extensions = {
            ext.lower() for extensions in _extensions_by_mime.values() for ext in extensions
        }
        _mimes_without_extension = sorted(mime for mime, exts in _extensions_by_mime.items() if not exts)
        if _mimes_without_extension:
            # WARNING, not debug: some deployments only surface WARNING+ before
            # setup_logging runs, and this only fires when the feature is used.
            logger.warning(
                f"No filename extension is known for {_mimes_without_extension}; documents carrying one of "
                "these types are matched by their declared MIME type only"
            )

        # =====================================================================
        # PARALLEL CHUNKED DOWNLOADS (issue #183)
        # =====================================================================
        # Split a single large file into chunks fetched concurrently over
        # several MTProto senders to one DC, then reassemble by exact offset.
        # Default OFF: opening N senders looks aggressive to Telegram and
        # multiplies FloodWait exposure, so this is opt-in and only kicks in
        # above a size threshold. Small files and photos stay single-stream.
        self.parallel_download_enabled = _parse_bool(os.getenv("PARALLEL_DOWNLOAD_ENABLED"), default=False)
        # Only files at/above this size use the parallel path (smaller files
        # gain nothing and pay pure overhead). Clamped to a sane floor.
        self.parallel_download_min_size_mb = max(1, int(os.getenv("PARALLEL_DOWNLOAD_MIN_SIZE_MB", "20")))
        # Concurrent senders per file. Hard-capped well under Telegram's ~20
        # connection cliff to stay safe for an unattended, scheduled tool.
        self.parallel_download_connections = max(2, min(8, int(os.getenv("PARALLEL_DOWNLOAD_CONNECTIONS", "4"))))
        # Seconds a single chunk request may go unanswered before the parallel
        # transfer is abandoned (dead connection) and the file is retried
        # single-stream. Floor of 10s so a typo cannot make every chunk time out.
        self.parallel_download_chunk_timeout = max(
            10.0, float(os.getenv("PARALLEL_DOWNLOAD_CHUNK_TIMEOUT_SECONDS", "120"))
        )
        # Per-request chunk size in KiB. Must be a 4 KiB multiple that divides
        # 1 MiB and is <= 512 KiB (Telegram getFile constraints); invalid values
        # fall back to the 512 KiB maximum. Peak memory ~= connections * part.
        self.parallel_download_part_size_kb = self._parse_part_size_kb(
            os.getenv("PARALLEL_DOWNLOAD_PART_SIZE_KB", "512")
        )

        # Batch processing configuration
        self.batch_size = int(os.getenv("BATCH_SIZE", "100"))
        # How often to checkpoint sync progress (every N batch inserts)
        # Lower = better crash recovery, higher = fewer DB writes
        self.checkpoint_interval = max(1, int(os.getenv("CHECKPOINT_INTERVAL", "1")))

        # Database Configuration
        # Timeout for SQLite operations (seconds).
        # Increase this if you experience "database is locked" errors (e.g., on Unraid/slow disks).
        # Default increased to 60s for better resilience with concurrent access (backup + web viewer).
        self.database_timeout = float(os.getenv("DATABASE_TIMEOUT", "60.0"))

        # =====================================================================
        # CHAT FILTERING - Two Modes
        # =====================================================================
        #
        # MODE 1: Whitelist Mode (simple) - set CHAT_IDS
        #   CHAT_IDS=-100id1,-100id2   → Backup ONLY these specific chats
        #   When set, CHAT_TYPES and all INCLUDE/EXCLUDE filters are IGNORED
        #
        # MODE 2: Type-based Mode (default) - use CHAT_TYPES + INCLUDE/EXCLUDE
        #   CHAT_TYPES=private,groups,bots  → Backup all chats of these types
        #   *_INCLUDE_CHAT_IDS         → ALSO include these (additive)
        #   *_INCLUDE_FOLDER_IDS       → ALSO include a Telegram folder's chats
        #                                (additive, same tier as *_INCLUDE_CHAT_IDS,
        #                                opt-in, default OFF; see should_backup_chat)
        #   *_EXCLUDE_CHAT_IDS         → Exclude these (takes priority over both)
        #
        # PRECEDENCE (see should_backup_chat for the authoritative order):
        #   1. CHAT_IDS whitelist mode        → ignores everything below,
        #                                        including *_INCLUDE_FOLDER_IDS
        #   2. *_EXCLUDE_CHAT_IDS             → always wins
        #   3-4. *_INCLUDE_CHAT_IDS ∪ *_INCLUDE_FOLDER_IDS chat ids (additive,
        #        same priority tier as each other)
        #   5. CHAT_TYPES                     → only if no include list/folder is set
        #
        # =====================================================================

        # Whitelist mode: CHAT_IDS takes absolute priority
        # When set, ONLY these chats are backed up - nothing else
        self.chat_ids = self._parse_id_list(os.getenv("CHAT_IDS", ""))
        self.whitelist_mode = len(self.chat_ids) > 0

        # Type-based mode (only used if CHAT_IDS is not set)
        chat_types_env = os.environ.get("CHAT_TYPES")
        if chat_types_env is None:
            # Not set at all, use default (backup all types)
            chat_types_str = "private,groups,channels"
        else:
            # Explicitly set (even if empty string)
            chat_types_str = chat_types_env
        self.chat_types = [ct.strip().lower() for ct in chat_types_str.split(",") if ct.strip()]
        self._validate_chat_types()

        # Granular chat ID filters (only used in type-based mode)
        # Global filters (backward compatibility with old names)
        self.global_include_ids = self._parse_id_list(
            os.getenv("GLOBAL_INCLUDE_CHAT_IDS") or os.getenv("INCLUDE_CHAT_IDS", "")
        )
        self.global_exclude_ids = self._parse_id_list(
            os.getenv("GLOBAL_EXCLUDE_CHAT_IDS") or os.getenv("EXCLUDE_CHAT_IDS", "")
        )

        # Per-type filters
        self.private_include_ids = self._parse_id_list(os.getenv("PRIVATE_INCLUDE_CHAT_IDS", ""))
        self.private_exclude_ids = self._parse_id_list(os.getenv("PRIVATE_EXCLUDE_CHAT_IDS", ""))

        self.groups_include_ids = self._parse_id_list(os.getenv("GROUPS_INCLUDE_CHAT_IDS", ""))
        self.groups_exclude_ids = self._parse_id_list(os.getenv("GROUPS_EXCLUDE_CHAT_IDS", ""))

        self.channels_include_ids = self._parse_id_list(os.getenv("CHANNELS_INCLUDE_CHAT_IDS", ""))
        self.channels_exclude_ids = self._parse_id_list(os.getenv("CHANNELS_EXCLUDE_CHAT_IDS", ""))

        # Delete what the archive already holds for a chat in any *_EXCLUDE_CHAT_IDS
        # list (its rows, media folder and avatars). Off by default: excluding a chat
        # stops capturing it, and what was captured stays unless the operator asks.
        self.exclude_delete_existing = _parse_bool(os.getenv("EXCLUDE_DELETE_EXISTING"), default=False)

        # =====================================================================
        # FOLDER-BASED INCLUDE (opt-in, default OFF)
        # =====================================================================
        # Back up whatever a Telegram folder (dialog filter) currently
        # contains. Membership is a live snapshot, refreshed once per backup
        # cycle by TelegramBackup._sync_folder_include_filters via
        # GetDialogFiltersRequest, so a chat someone adds to the folder in the
        # Telegram app is picked up on the very next scheduled run -- no
        # config edit or restart needed.
        #
        # A configured folder id is ADDITIVE at the same priority tier as the
        # matching *_INCLUDE_CHAT_IDS list (see should_backup_chat steps 3-4):
        # it does not widen CHAT_TYPES, and CHAT_IDS whitelist mode ignores it
        # entirely, same as every other include filter. A *_EXCLUDE_CHAT_IDS
        # entry still wins over a folder id (step 2 runs first).
        #
        # Only a folder's EXPLICIT membership (pinned + include peers) is
        # honored. Category-flag membership (e.g. a folder built only from
        # "all groups"/"all channels" toggles, no picked chats) is NOT
        # evaluated in this port -- the refresh runs before the dialog list is
        # fetched, so no chat's type/contact facts are on hand yet to test a
        # flag against (see folder_utils.FolderPeers for the alternative not
        # taken). List the target chats explicitly in the Telegram folder, or
        # use *_INCLUDE_CHAT_IDS, for a flag-only folder. A configured folder
        # id Telegram can't resolve (deleted, wrong number), or one that
        # resolves to zero explicit peers (a flag-only folder), fails closed
        # -- it admits nothing, it does not fall back to "all chats of that
        # type".
        self.global_include_folder_ids = self._parse_id_list(
            os.getenv("GLOBAL_INCLUDE_FOLDER_IDS") or os.getenv("INCLUDE_FOLDER_IDS", "")
        )
        self.private_include_folder_ids = self._parse_id_list(os.getenv("PRIVATE_INCLUDE_FOLDER_IDS", ""))
        self.groups_include_folder_ids = self._parse_id_list(os.getenv("GROUPS_INCLUDE_FOLDER_IDS", ""))
        self.channels_include_folder_ids = self._parse_id_list(os.getenv("CHANNELS_INCLUDE_FOLDER_IDS", ""))

        # Live-resolved membership of the folders above; empty (adds nothing)
        # until the first successful refresh, and left untouched -- not
        # cleared -- if a cycle's folder fetch fails, so a transient API
        # hiccup never un-backs-up a chat mid-run.
        self.global_include_folder_chat_ids: frozenset = frozenset()
        self.private_include_folder_chat_ids: frozenset = frozenset()
        self.groups_include_folder_chat_ids: frozenset = frozenset()
        self.channels_include_folder_chat_ids: frozenset = frozenset()

        # Priority chats - these are processed FIRST in all backup/sync operations
        # Useful for ensuring important chats are always backed up first
        self.priority_chat_ids = self._parse_id_list(os.getenv("PRIORITY_CHAT_IDS", ""))

        # Skip media downloads for specific chats (but still backup message text)
        self.skip_media_chat_ids = self._parse_id_list(os.getenv("SKIP_MEDIA_CHAT_IDS", ""))
        # Delete existing media files and records for chats in skip list (reclaim storage)
        # Off by default: skipping a chat's media going forward must not delete the
        # media already archived for it (on a deduplicated archive it frees nothing
        # anyway, since the shared files stay).
        self.skip_media_delete_existing = os.getenv("SKIP_MEDIA_DELETE_EXISTING", "false").lower() == "true"

        # Skip specific topics inside forum supergroups
        # Format: SKIP_TOPIC_IDS=-1001234567890:42,-1001234567890:1337
        # Each entry is chat_id:topic_id — skips that topic but keeps the rest of the chat
        self.skip_topic_ids = self._parse_topic_skip_list(os.getenv("SKIP_TOPIC_IDS", ""))

        # Session configuration
        self.session_name = os.getenv("SESSION_NAME", "telegram_backup")
        self.telegram_proxy = build_telegram_proxy_from_env()
        self.telegram_device_model = telegram_device_model_from_env()

        # Logging
        log_level = os.getenv("LOG_LEVEL", "INFO").upper()
        # Handle common alias: WARN -> WARNING (Python uses WARNING, not WARN)
        if log_level == "WARN":
            log_level = "WARNING"
        self.log_level = getattr(logging, log_level, logging.INFO)

        # Derived paths
        # Store session in a separate directory from backups
        # If BACKUP_PATH is /data/backups, session goes to /data/session
        backup_parent = os.path.dirname(self.backup_path.rstrip("/\\"))
        self.session_dir = os.path.abspath(os.getenv("SESSION_DIR", os.path.join(backup_parent, "session")))
        self.session_path = os.path.join(self.session_dir, self.session_name)

        # Database path configuration
        # Default: inside backup_path
        # Can be overridden by DATABASE_PATH (full path) or DATABASE_DIR (directory)
        db_path_env = os.getenv("DATABASE_PATH")
        db_dir_env = os.getenv("DATABASE_DIR")

        if db_path_env:
            self.database_path = os.path.abspath(db_path_env)
        elif db_dir_env:
            self.database_path = os.path.abspath(os.path.join(db_dir_env, "telegram_backup.db"))
        else:
            db_path_v3 = os.getenv("DB_PATH")
            if db_path_v3:
                self.database_path = os.path.abspath(db_path_v3)
            else:
                self.database_path = os.path.join(self.backup_path, "telegram_backup.db")

        self.media_path = os.path.join(self.backup_path, "media")

        # Ensure directories exist
        self._ensure_directories()

        # Sync options for exact Telegram mirroring (WARNING: expensive operation)
        # When enabled, checks all backed up messages for deletions/edits on Telegram
        self.sync_deletions_edits = os.getenv("SYNC_DELETIONS_EDITS", "false").lower() == "true"
        # SYNC_DELETIONS_EDITS_DAYS: limit that sync to messages posted in the last N
        # days. Telegram answers about 300 ids per 30 s by id, so a full sweep of
        # millions of messages takes days. 0 (default) re-reads every stored message.
        # Floored at 0; a non-number stops startup (float() raises ValueError).
        self.sync_deletions_edits_days = max(0.0, float(os.getenv("SYNC_DELETIONS_EDITS_DAYS", "0") or "0"))
        # SYNC_DELETIONS_EDITS_OLDER_PER_RUN: with a window set, also re-check up to
        # this many OLDER messages per run, rotating over the chats whose last full
        # pass is oldest. 0 (default) leaves older messages to a run with
        # SYNC_DELETIONS_EDITS_DAYS=0, as before. Floored at 0; a non-integer
        # stops startup (int() raises ValueError).
        self.sync_deletions_edits_older_per_run = max(
            0, int(os.getenv("SYNC_DELETIONS_EDITS_OLDER_PER_RUN", "0") or "0")
        )

        # Media verification mode
        # When enabled, checks all media files on disk and re-downloads missing/corrupted ones
        # Useful for recovering from interrupted backups or deleted media files
        self.verify_media = os.getenv("VERIFY_MEDIA", "false").lower() == "true"

        # Gap-fill mode: detect and recover skipped messages
        # When enabled, runs after each scheduled backup to find and fill gaps
        # in message ID sequences caused by API errors or interruptions
        self.fill_gaps = os.getenv("FILL_GAPS", "false").lower() == "true"
        self.gap_threshold = int(os.getenv("GAP_THRESHOLD", "50"))

        # Early stop: stop scanning after N consecutive chats with 0 new messages
        # Only applies on incremental runs (not initial backup). Set 0 to disable.
        self.early_stop_threshold = int(os.getenv("EARLY_STOP_THRESHOLD", "20"))

        # Real-time listener mode
        # When enabled, runs a background listener that catches message edits and deletions
        # in real-time instead of batch-checking on each backup run
        self.enable_listener = os.getenv("ENABLE_LISTENER", "false").lower() == "true"

        # Listener activation mode (takes priority over ENABLE_LISTENER)
        # 'auto': Start when viewers connect, stop when all disconnect (+ grace period)
        # 'always': Always run (same as old ENABLE_LISTENER=true)
        # 'off': Never run listener
        listener_mode_env = os.getenv("LISTENER_MODE", "").lower()
        if listener_mode_env in ("auto", "always", "off"):
            self.listener_mode = listener_mode_env
        elif self.enable_listener:
            self.listener_mode = "always"  # Backward compat: ENABLE_LISTENER=true -> always
        else:
            self.listener_mode = "off"

        # Grace period before stopping listener after last viewer disconnects (seconds)
        # Only applies when LISTENER_MODE=auto
        self.listener_grace_period = int(os.getenv("LISTENER_GRACE_PERIOD", "300"))

        # Listener granular controls (only apply when ENABLE_LISTENER=true)
        # LISTEN_EDITS: Apply text edits to backed up messages (safe, just updates text)
        self.listen_edits = os.getenv("LISTEN_EDITS", "true").lower() == "true"

        # LISTEN_DELETIONS: Handle deletion events from Telegram.
        # DEFAULT FALSE preserves archive data by ignoring deletion events.
        self.listen_deletions = _parse_bool(os.getenv("LISTEN_DELETIONS"), default=False)
        # DELETION_MODE controls what happens when deletion handling is enabled
        # (soft is the default: the archive keeps what it captured):
        # - hard: legacy mirror behavior; remove the archived message, its media rows
        #   and their files (a file another row still names is kept)
        # - soft: keep archived messages and mark them deleted
        self.deletion_mode = os.getenv("DELETION_MODE", "soft").strip().lower()
        if self.deletion_mode not in {"hard", "soft"}:
            raise ValueError("DELETION_MODE must be either 'hard' or 'soft'")

        # LISTEN_NEW_MESSAGES: Save new messages to backup in real-time
        # When enabled, new messages are saved immediately instead of waiting for scheduled backup
        # This provides true real-time backup but may increase API usage
        self.listen_new_messages = os.getenv("LISTEN_NEW_MESSAGES", "true").lower() == "true"

        # LISTEN_NEW_MESSAGES_MEDIA: Also download media in real-time (not just text)
        # When disabled (default), media is marked for download on next scheduled backup
        # When enabled, media is downloaded immediately - more API usage but instant availability
        self.listen_new_messages_media = os.getenv("LISTEN_NEW_MESSAGES_MEDIA", "false").lower() == "true"

        # LISTEN_CHAT_ACTIONS: Track chat photo changes, member joins/leaves, title changes
        # When enabled, updates to chat metadata are captured in real-time
        self.listen_chat_actions = os.getenv("LISTEN_CHAT_ACTIONS", "true").lower() == "true"

        # Note: LISTEN_ALBUMS removed - albums are automatically handled via grouped_id
        # in the NewMessage handler. The viewer groups messages by grouped_id.

        # =====================================================================
        # MEDIA DEDUPLICATION
        # =====================================================================
        # DEDUPLICATE_MEDIA: Use symlinks to avoid storing duplicate files
        # When enabled (default), files shared across multiple chats are stored once
        # in a _shared directory and symlinked from chat directories.
        # Saves significant disk space when same media is shared across chats.
        self.deduplicate_media = os.getenv("DEDUPLICATE_MEDIA", "true").lower() == "true"

        # =====================================================================
        # ZERO-FOOTPRINT MASS OPERATION PROTECTION
        # =====================================================================
        # Operations are BUFFERED before being applied. If a burst is detected,
        # the ENTIRE buffer is discarded - ZERO changes written to your backup.
        #
        # THRESHOLD: How many operations trigger protection (default: 10 - aggressive!)
        # WINDOW: Time window for counting operations (default: 30 seconds)
        # BUFFER_DELAY: How long ops wait before applying (default: 2.0 seconds)
        #
        # Example: If >10 deletions arrive within 30s, all are discarded
        self.mass_operation_threshold = int(os.getenv("MASS_OPERATION_THRESHOLD", "10"))
        self.mass_operation_window_seconds = int(os.getenv("MASS_OPERATION_WINDOW_SECONDS", "30"))
        self.mass_operation_buffer_delay = float(os.getenv("MASS_OPERATION_BUFFER_DELAY", "2.0"))

        # =====================================================================
        # GROUP → SUPERGROUP MIGRATION FOLLOWING (issue #228)
        # =====================================================================
        # When a basic group is upgraded to a supergroup it is assigned a brand
        # new channel id. Neither the live NewMessage handler nor the ChatAction
        # handler sees the migration service message (Telethon exposes it to
        # neither), so capture of the group silently stops at the old id. The
        # scheduled sweep therefore ALWAYS warns (count-only) when a tracked
        # group has migrated to a supergroup that is not in scope.
        # FOLLOW_CHAT_MIGRATIONS (default OFF) additionally makes the archiver
        # adopt the new supergroup id automatically: it is persisted to the
        # metadata KV and merged into the effective backup + listener scope so
        # capture continues seamlessly without editing GROUPS_INCLUDE_CHAT_IDS.
        self.follow_chat_migrations = _parse_bool(os.getenv("FOLLOW_CHAT_MIGRATIONS"), default=False)

        # Display chat IDs - restrict viewer to specific chats only
        # Useful for sharing public channel viewers without exposing other chats
        self.display_chat_ids = self._parse_id_list(os.getenv("DISPLAY_CHAT_IDS", ""))

        # Timezone configuration for viewer display
        # Defaults to Europe/Madrid if not specified
        # Validated here: the stats scheduler builds ZoneInfo(viewer_timezone) in a
        # retry loop that would otherwise log and sleep every hour, forever, on a
        # misspelled zone name.
        viewer_timezone = os.getenv("VIEWER_TIMEZONE", "Europe/Madrid")
        try:
            ZoneInfo(viewer_timezone)
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            logger.warning(f"VIEWER_TIMEZONE {viewer_timezone!r} is not a known timezone; falling back to UTC")
            viewer_timezone = "UTC"
        self.viewer_timezone = viewer_timezone

        # Viewer notifications (internal use, prefer PUSH_NOTIFICATIONS)
        self.enable_notifications = os.getenv("ENABLE_NOTIFICATIONS", "false").lower() == "true"

        # Push notifications mode: 'off', 'basic', 'full'
        # - off: No notifications
        # - basic: In-browser notifications only (tab must be open)
        # - full: Web Push notifications (work even with browser closed, persistent subscriptions)
        push_mode = os.getenv("PUSH_NOTIFICATIONS", "basic").lower()
        self.push_notifications = push_mode if push_mode in ("off", "basic", "full") else "basic"

        # VAPID keys for Web Push (auto-generated if not provided)
        # Generate your own with: npx web-push generate-vapid-keys
        self.vapid_private_key = os.getenv("VAPID_PRIVATE_KEY", "")
        self.vapid_public_key = os.getenv("VAPID_PUBLIC_KEY", "")
        self.vapid_contact = os.getenv("VAPID_CONTACT", "mailto:admin@example.com")

        # =====================================================================
        # AI ASSISTANT
        # =====================================================================
        self.ai_api_key = os.getenv("AI_API_KEY", "")
        self.ai_base_url = os.getenv("AI_BASE_URL", "https://api.z.ai/api/coding/paas/v4")
        self.ai_model = os.getenv("AI_MODEL", "GLM-5")

        # =====================================================================
        # SEMANTIC SEARCH (Ollama embeddings)
        # =====================================================================
        # URL of the Ollama API (use host.docker.internal for Docker containers)
        self.ollama_url = os.getenv("OLLAMA_URL", "http://host.docker.internal:11434")
        self.ollama_embed_model = os.getenv("OLLAMA_EMBED_MODEL", "qwen3-embedding:8b")
        # Max messages per embedding batch request
        self.ollama_embed_batch = int(os.getenv("OLLAMA_EMBED_BATCH", "50"))

        # =====================================================================
        # OCR CONFIGURATION
        # =====================================================================
        # Global kill switch — overrides per-chat toggles
        self.ocr_enabled = os.getenv("OCR_ENABLED", "true").lower() == "true"
        # Rate limit: max images processed per second (0.5 = 1 every 2s)
        self.ocr_rate_limit = float(os.getenv("OCR_RATE_LIMIT", "0.5"))
        # Batch size per worker cycle
        self.ocr_batch_size = int(os.getenv("OCR_BATCH_SIZE", "20"))
        # Worker poll interval in seconds (how often to check for pending work)
        self.ocr_poll_interval = int(os.getenv("OCR_POLL_INTERVAL", "60"))

        # =====================================================================
        # TRANSLATION CONFIGURATION
        # =====================================================================
        # Global kill switch — overrides per-chat toggles
        self.translation_enabled = os.getenv("TRANSLATION_ENABLED", "true").lower() == "true"
        # Rate limit: max messages translated per second
        self.translation_rate_limit = float(os.getenv("TRANSLATION_RATE_LIMIT", "0.5"))
        # Batch size per worker cycle
        self.translation_batch_size = int(os.getenv("TRANSLATION_BATCH_SIZE", "20"))
        # Worker poll interval in seconds
        self.translation_poll_interval = int(os.getenv("TRANSLATION_POLL_INTERVAL", "60"))
        # Default target language
        self.translation_target_lang = os.getenv("TRANSLATION_TARGET_LANG", "en")

        # Stats calculation schedule
        # Daily calculation of statistics (chat counts, message counts, etc.)
        # Default: 03:00 (3am) in the configured viewer timezone
        # Documented as 0-23; validated for the same reason as the timezone
        # (now.replace(hour=24) would raise inside the scheduler every hour).
        stats_hour_raw = os.getenv("STATS_CALCULATION_HOUR", "3")
        try:
            stats_hour = int(stats_hour_raw)
        except ValueError:
            stats_hour = -1
        if not 0 <= stats_hour <= 23:
            logger.warning(f"STATS_CALCULATION_HOUR {stats_hour_raw!r} is not an hour in 0-23; using 3")
            stats_hour = 3
        self.stats_calculation_hour = stats_hour

        # Show stats in viewer UI
        # When disabled, hides the stats dropdown next to "Telegram Archive" title
        # Useful for restricted viewers where you don't want to expose total counts
        self.show_stats = os.getenv("SHOW_STATS", "true").lower() == "true"


    def log_summary(self) -> None:
        """Log the effective configuration.

        Called by each entrypoint after setup_logging(): logging from __init__ ran
        before the handlers existed, so the summary never reached the container log.
        """
        logger.info("Configuration loaded successfully")
        logger.debug(f"Backup path: {self.backup_path}")
        logger.debug(f"Download media: {self.download_media}")
        if self.download_media_types:
            logger.info(f"Download media types filter active: {sorted(self.download_media_types)}")
        if self.download_document_mime_types:
            logger.info(f"Download document MIME types filter active: {sorted(self.download_document_mime_types)}")
        if self.has_folder_include_filters:
            logger.info(
                "Folder-based include filters configured (global=%d, private=%d, groups=%d, channels=%d); "
                "membership refreshes at the start of every backup cycle",
                len(self.global_include_folder_ids),
                len(self.private_include_folder_ids),
                len(self.groups_include_folder_ids),
                len(self.channels_include_folder_ids),
            )

        # Log filtering mode
        if self.whitelist_mode:
            logger.info(f"Filter mode: WHITELIST - backing up ONLY {len(self.chat_ids)} specific chats")
            logger.debug(f"  CHAT_IDS: {self.chat_ids}")
        else:
            logger.debug("Filter mode: TYPE-BASED")
            logger.debug(f"  Chat types: {self.chat_types}")
        logger.debug(f"Schedule: {self.schedule}")
        if self.sync_deletions_edits:
            days = sync_deletions_edits_window(self)
            if days > 0:
                logger.warning(
                    f"SYNC_DELETIONS_EDITS enabled - this will check messages from the last {days:g} days "
                    "for deletions/edits"
                )
                budget = sync_deletions_edits_older_budget(self)
                if budget > 0:
                    logger.warning(
                        f"SYNC_DELETIONS_EDITS_OLDER_PER_RUN={budget} - each run also re-checks up to {budget} "
                        "older messages, rotating over the chats whose last full pass is oldest"
                    )
            else:
                logger.warning(
                    "SYNC_DELETIONS_EDITS enabled - this will check ALL messages for deletions/edits (expensive!)"
                )
        if self.verify_media:
            logger.info("VERIFY_MEDIA enabled - will check for missing/corrupted media files and re-download them")
        if self.parallel_download_enabled:
            logger.info(
                "PARALLEL_DOWNLOAD enabled - files >=%dMB use %d senders, %dKB chunks (peak mem ~%dKB/file)",
                self.parallel_download_min_size_mb,
                self.parallel_download_connections,
                self.parallel_download_part_size_kb,
                self.parallel_download_connections * self.parallel_download_part_size_kb,
            )
        if self.listener_mode == "auto":
            logger.info(
                f"LISTENER_MODE=auto - listener activates on viewer presence "
                f"(grace: {self.listener_grace_period}s)"
            )
        elif self.listener_mode == "always":
            logger.info("LISTENER_MODE=always - listener always active")
        if self.enable_listener:
            logger.info(f"  LISTEN_EDITS: {self.listen_edits}")
            if self.listen_deletions:
                if self.deletion_mode == "soft":
                    logger.warning(
                        "  LISTEN_DELETIONS: true, DELETION_MODE=soft (default) - Messages will be marked deleted"
                    )
                else:
                    logger.warning(
                        "  ⚠️ LISTEN_DELETIONS: true, DELETION_MODE=hard - Messages will be DELETED from backup!"
                    )
            else:
                logger.info("  LISTEN_DELETIONS: false (backup protected)")
            if self.listen_new_messages:
                logger.info("  LISTEN_NEW_MESSAGES: true - New messages saved in real-time!")
            else:
                logger.info("  LISTEN_NEW_MESSAGES: false (messages saved on scheduled backup)")
            if self.listen_chat_actions:
                logger.info("  LISTEN_CHAT_ACTIONS: true - Chat metadata changes tracked!")
            logger.info(
                f"  Mass operation protection: block if >{self.mass_operation_threshold} ops in {self.mass_operation_window_seconds}s"
            )
        if self.follow_chat_migrations:
            logger.info(
                "FOLLOW_CHAT_MIGRATIONS enabled - will adopt the new supergroup id after a group→supergroup migration"
            )
        if self.display_chat_ids:
            logger.info(f"Display mode: Viewer restricted to chat IDs {self.display_chat_ids}")
        if self.exclude_delete_existing:
            logger.warning("EXCLUDE_DELETE_EXISTING enabled - archived rows and files of excluded chats will be DELETED")
        elif self.global_exclude_ids or self.private_exclude_ids or self.groups_exclude_ids or self.channels_exclude_ids:
            logger.info(
                "Excluded chats are not backed up (existing rows and files are kept; "
                "EXCLUDE_DELETE_EXISTING=true deletes them)"
            )
        if self.skip_media_chat_ids:
            cleanup_status = "will delete existing media" if self.skip_media_delete_existing else "keeps existing media"
            logger.info(f"Media downloads skipped for chat IDs: {self.skip_media_chat_ids} ({cleanup_status})")
        if self.skip_topic_ids:
            total_topics = sum(len(t) for t in self.skip_topic_ids.values())
            logger.info(f"Topic filtering: skipping {total_topics} topic(s) across {len(self.skip_topic_ids)} chat(s)")
        if self.telegram_proxy:
            if self.telegram_proxy["proxy_type"] == "mtproxy":
                logger.info("Telegram proxy enabled (type=mtproxy)")
            else:
                logger.info("Telegram proxy enabled (type=socks5, rdns=%s)", self.telegram_proxy["rdns"])
            logger.debug(
                "Telegram proxy endpoint: %s:%s",
                self.telegram_proxy["addr"],
                self.telegram_proxy["port"],
            )

    def _parse_part_size_kb(self, value: str | None) -> int:
        """Parse PARALLEL_DOWNLOAD_PART_SIZE_KB, clamping to a valid getFile size.

        Telegram requires the per-request limit to be a multiple of 4 KiB that
        divides 1 MiB and is at most 512 KiB. An invalid or out-of-range value
        is clamped to 512 KiB (the maximum, fewest requests) rather than raising,
        so a misconfigured knob never aborts an unattended backup.
        """
        valid = (4, 8, 16, 32, 64, 128, 256, 512)
        try:
            kb = int(value) if value else 512
        except ValueError:
            kb = 512
        if kb in valid:
            return kb
        # Snap down to the largest valid size not exceeding the request.
        for candidate in reversed(valid):
            if kb >= candidate:
                return candidate
        return valid[0]

    def get_parallel_download_min_size_bytes(self) -> int:
        """Minimum file size (bytes) that triggers the parallel download path."""
        return self.parallel_download_min_size_mb * 1024 * 1024

    def get_parallel_download_part_size_bytes(self) -> int:
        """Per-request chunk size in bytes for parallel downloads."""
        return self.parallel_download_part_size_kb * 1024

    def _parse_id_list(self, id_str: str) -> set:
        """Parse comma-separated ID string into a set of integers."""
        if not id_str or not id_str.strip():
            return set()
        return {int(id.strip()) for id in id_str.split(",") if id.strip()}

    def _parse_topic_skip_list(self, skip_str: str) -> dict[int, set[int]]:
        """Parse SKIP_TOPIC_IDS into {chat_id: {topic_id, ...}}.

        Format: chat_id:topic_id,chat_id:topic_id,...
        Example: -1001234567890:42,-1001234567890:1337,-1009876543210:7
        """
        result: dict[int, set[int]] = {}
        if not skip_str or not skip_str.strip():
            return result
        for entry in skip_str.split(","):
            entry = entry.strip()
            if not entry:
                continue
            if ":" not in entry:
                raise ValueError(f"Invalid SKIP_TOPIC_IDS entry '{entry}': expected format chat_id:topic_id")
            chat_part, topic_part = entry.split(":", 1)
            try:
                chat_id = int(chat_part.strip())
                topic_id = int(topic_part.strip())
            except ValueError as e:
                raise ValueError(
                    f"Invalid SKIP_TOPIC_IDS entry '{entry}': chat_id and topic_id must be integers"
                ) from e
            result.setdefault(chat_id, set()).add(topic_id)
        return result

    # Id-carrying filter fields that the -100 prefix auto-correct applies to.
    _FILTER_ID_SET_FIELDS = (
        "chat_ids",
        "global_include_ids",
        "global_exclude_ids",
        "private_include_ids",
        "private_exclude_ids",
        "groups_include_ids",
        "groups_exclude_ids",
        "channels_include_ids",
        "channels_exclude_ids",
        "priority_chat_ids",
        "skip_media_chat_ids",
    )

    def normalize_filter_ids(self, existing_ids: set) -> tuple[int, int]:
        """Auto-correct configured chat ids against the archived chats.

        Rewrites every id-set filter and the SKIP_TOPIC_IDS chat keys in place.
        Returns (corrected, unresolved) counts; ids are never logged.
        """
        from .message_utils import normalize_configured_chat_ids

        corrected_total = 0
        unresolved_total = 0
        for name in self._FILTER_ID_SET_FIELDS:
            current = getattr(self, name, None)
            if not current:
                continue
            normalized, corrected, unresolved = normalize_configured_chat_ids(set(current), existing_ids)
            if corrected:
                setattr(self, name, normalized)
            corrected_total += corrected
            unresolved_total += unresolved
        if corrected_total:
            self.whitelist_mode = len(self.chat_ids) > 0

        if self.skip_topic_ids:
            rebuilt: dict[int, set[int]] = {}
            topic_corrected = 0
            for key, topics in self.skip_topic_ids.items():
                new_key = key
                if key not in existing_ids:
                    if key > 0 and -1000000000000 - key in existing_ids:
                        new_key = -1000000000000 - key
                        topic_corrected += 1
                    else:
                        unresolved_total += 1
                rebuilt.setdefault(new_key, set()).update(topics)
            if topic_corrected:
                self.skip_topic_ids = rebuilt
            corrected_total += topic_corrected
        return corrected_total, unresolved_total

    def should_skip_topic(self, chat_id: int, topic_id: int | None) -> bool:
        """Check if a specific topic in a chat should be skipped.

        Args:
            chat_id: Telegram chat ID (marked format)
            topic_id: Forum topic ID (reply_to_top_id), or None for non-topic messages

        Returns:
            True if this topic should be skipped, False otherwise
        """
        if not self.skip_topic_ids:
            return False
        skip_set = self.skip_topic_ids.get(chat_id)
        if skip_set is None:
            return False
        if topic_id is None:
            # General-topic messages carry no reply_to metadata (Telegram omits
            # top_msg_id for "General"), and the archive files them under topic 1,
            # so excluding topic 1 must exclude them too.
            return 1 in skip_set
        return topic_id in skip_set

    def _get_required_env(self, key: str, value_type: type):
        """
        Get a required environment variable and convert to specified type.

        Args:
            key: Environment variable name
            value_type: Type to convert the value to (int or str)

        Returns:
            Converted environment variable value

        Raises:
            ValueError: If environment variable is not set
        """
        value = os.getenv(key)
        if value is None or value == "":
            raise ValueError(
                f"Required environment variable '{key}' is not set. Please set it in your .env file or environment."
            )

        try:
            if value_type == int:
                return int(value)
            return value
        except ValueError as e:
            raise ValueError(f"Environment variable '{key}' must be a valid {value_type.__name__}: {e}")

    def _validate_chat_types(self):
        """Validate that chat types are valid options.

        Empty chat_types list is allowed - this enables "whitelist-only" mode
        where only explicitly included chat IDs are backed up.
        """
        valid_types = {"private", "groups", "channels", "bots"}
        invalid_types = set(self.chat_types) - valid_types

        if invalid_types:
            raise ValueError(f"Invalid chat types: {invalid_types}. Valid options are: {valid_types}")

    def _validate_media_types(self):
        """Validate that DOWNLOAD_MEDIA_TYPES tokens are known, downloadable media types.

        Empty set is allowed - it means "download every media type" (the default).
        """
        invalid_types = self.download_media_types - _VALID_MEDIA_TYPES

        if invalid_types:
            raise ValueError(f"Invalid media types: {invalid_types}. Valid options are: {sorted(_VALID_MEDIA_TYPES)}")

    def _validate_document_mime_types(self, raw_values: list[str]):
        """Validate that DOWNLOAD_DOCUMENT_MIME_TYPES values are full MIME types.

        Empty list is allowed - it means "download every document". A value
        that can never match anything (a wildcard like ``image/*``, or a bare
        extension like ``pdf``) must fail here rather than quietly archiving
        zero document bodies with only a debug line to explain why.
        """
        invalid_types = sorted(raw for raw in raw_values if not _MIME_TYPE_RE.fullmatch(_normalize_mime_type(raw)))

        if invalid_types:
            raise ValueError(
                f"Invalid document MIME types: {invalid_types}. Each value must be a full type/subtype "
                "such as 'application/pdf'; wildcards and bare extensions are not supported."
            )

    def _ensure_directories(self):
        """Create necessary directories if they don't exist."""
        os.makedirs(self.backup_path, exist_ok=True)
        os.makedirs(self.session_dir, exist_ok=True)

        # Ensure database directory exists
        db_dir = os.path.dirname(self.database_path)
        os.makedirs(db_dir, exist_ok=True)

        if self.download_media:
            os.makedirs(self.media_path, exist_ok=True)

    def should_backup_chat_type(self, is_user: bool, is_group: bool, is_channel: bool, is_bot: bool = False) -> bool:
        """
        Determine if a chat should be backed up based on its type.

        Args:
            is_user: True if chat is a private conversation (non-bot)
            is_group: True if chat is a group
            is_channel: True if chat is a channel
            is_bot: True if chat is a bot conversation

        Returns:
            True if chat should be backed up, False otherwise
        """
        if is_bot and "bots" in self.chat_types:
            return True
        if is_user and "private" in self.chat_types:
            return True
        if is_group and "groups" in self.chat_types:
            return True
        if is_channel and "channels" in self.chat_types:
            return True
        return False

    def should_backup_chat(
        self, chat_id: int, is_user: bool, is_group: bool, is_channel: bool, is_bot: bool = False
    ) -> bool:
        """
        Determine if a chat should be backed up based on its ID and type.

        Two modes:

        MODE 1 - Whitelist Mode (CHAT_IDS is set):
            Backup ONLY the chats in CHAT_IDS. Everything else is ignored.
            Simple, explicit, no ambiguity.

        MODE 2 - Type-based Mode (CHAT_IDS not set):
            Filtering logic (Priority Order):
            1. Global Exclude (Blacklist) -> Skip
            2. Type-Specific Exclude -> Skip
            3. Global Include (+ folder) -> Backup (additive)
            4. Type-Specific Include (+ folder) -> Backup (additive for that type)
            5. Chat Type Filter (CHAT_TYPES) -> Backup if matches

            *_INCLUDE_FOLDER_IDS (opt-in, default OFF) is additive at the SAME
            priority tier as the matching *_INCLUDE_CHAT_IDS list in steps 3-4
            -- a folder id widens that include set, it never widens CHAT_TYPES
            and it plays no role in Whitelist Mode. Its live membership comes
            from TelegramBackup._sync_folder_include_filters, refreshed once
            per backup cycle; before the first successful refresh (or after a
            failed one) it contributes nothing, so the filter fails closed
            rather than admitting every chat of that type.

        Args:
            chat_id: Telegram chat ID
            is_user: True if chat is a private conversation (non-bot)
            is_group: True if chat is a group
            is_channel: True if chat is a channel
            is_bot: True if chat is a bot conversation

        Returns:
            True if chat should be backed up, False otherwise
        """
        # =====================================================================
        # MODE 1: Whitelist Mode - CHAT_IDS takes absolute priority
        # =====================================================================
        if self.whitelist_mode:
            return chat_id in self.chat_ids

        # =====================================================================
        # MODE 2: Type-based Mode
        # =====================================================================

        # 1. Global Exclude
        if chat_id in self.global_exclude_ids:
            return False

        # 2. Type-Specific Exclude (bots use private exclude lists)
        if (is_user or is_bot) and chat_id in self.private_exclude_ids:
            return False
        if is_group and chat_id in self.groups_exclude_ids:
            return False
        if is_channel and chat_id in self.channels_exclude_ids:
            return False

        # 3. Global Include (acts as whitelist - if set, ONLY these are backed
        # up), folder-resolved ids are additive alongside the static list
        if self.global_include_ids or self.global_include_folder_ids:
            return chat_id in self.global_include_ids or chat_id in self.global_include_folder_chat_ids

        # 4. Type-Specific Include (bots use private include lists; folder-
        # resolved ids are additive alongside the static *_INCLUDE_CHAT_IDS lists)
        if (is_user or is_bot) and (self.private_include_ids or self.private_include_folder_ids):
            return chat_id in self.private_include_ids or chat_id in self.private_include_folder_chat_ids
        if is_group and (self.groups_include_ids or self.groups_include_folder_ids):
            return chat_id in self.groups_include_ids or chat_id in self.groups_include_folder_chat_ids
        if is_channel and (self.channels_include_ids or self.channels_include_folder_ids):
            return chat_id in self.channels_include_ids or chat_id in self.channels_include_folder_chat_ids

        # 5. Chat Type Filter (only if no include lists are set)
        return self.should_backup_chat_type(is_user, is_group, is_channel, is_bot)

    @property
    def has_folder_include_filters(self) -> bool:
        """Whether any *_INCLUDE_FOLDER_IDS var is configured.

        Gates the extra live GetDialogFiltersRequest call each backup cycle
        (see TelegramBackup._sync_folder_include_filters) so a deployment not
        using this feature pays nothing extra for it.
        """
        return bool(
            self.global_include_folder_ids
            or self.private_include_folder_ids
            or self.groups_include_folder_ids
            or self.channels_include_folder_ids
        )

    def update_folder_resolved_chat_ids(
        self,
        *,
        global_ids: frozenset | set = frozenset(),
        private_ids: frozenset | set = frozenset(),
        group_ids: frozenset | set = frozenset(),
        channel_ids: frozenset | set = frozenset(),
    ) -> None:
        """Replace this cycle's live folder-membership snapshot used by should_backup_chat.

        Called once per backup cycle by TelegramBackup._sync_folder_include_filters
        after a successful GetDialogFiltersRequest refresh; a failed refresh
        simply does not call this, leaving the previous snapshot (or the empty
        default) in place.
        """
        self.global_include_folder_chat_ids = frozenset(global_ids)
        self.private_include_folder_chat_ids = frozenset(private_ids)
        self.groups_include_folder_chat_ids = frozenset(group_ids)
        self.channels_include_folder_chat_ids = frozenset(channel_ids)

    def get_max_media_size_bytes(self) -> int:
        """Maximum media file size in bytes; 0 (or negative) means no limit.

        It used to mean "skip every file with a nonzero size", silently.
        """
        if self.max_media_size_mb <= 0:
            return sys.maxsize
        return self.max_media_size_mb * 1024 * 1024

    def should_download_media_for_chat(self, chat_id: int) -> bool:
        """
        Determine if media should be downloaded for a specific chat.

        Args:
            chat_id: Telegram chat ID (marked format)

        Returns:
            True if media should be downloaded, False if skipped
        """
        # If global media download is disabled, return False
        if not self.download_media:
            return False

        # Check if chat is in skip list
        if chat_id in self.skip_media_chat_ids:
            return False

        return True

    def should_download_media_type(self, media_type: str | None) -> bool:
        """
        Determine if a classified media type passes DOWNLOAD_MEDIA_TYPES.

        Args:
            media_type: type string from BackupMediaMixin._get_media_type /
                TelegramListener._get_media_type

        Returns:
            True when the type is downloadable (empty filter = every type)
        """
        if not self.download_media_types:
            return True

        return media_type in self.download_media_types

    def document_mime_allowed(self, mime_type: str | None, file_name: str | None = None) -> bool:
        """
        Determine if a document passes DOWNLOAD_DOCUMENT_MIME_TYPES.

        Matches the declared MIME type exactly (case-insensitive) or, when the
        document carries a useless MIME (e.g. application/octet-stream), the
        filename extension derived from the configured MIME types.

        Args:
            mime_type: document MIME type (may be None)
            file_name: document filename (may be None)

        Returns:
            True when the document is downloadable (empty filter = every document)
        """
        if not self.download_document_mime_types:
            return True

        if mime_type and _normalize_mime_type(mime_type) in self.download_document_mime_types:
            return True

        if file_name:
            extension = os.path.splitext(file_name)[1].lower()
            if extension and extension in self.download_document_mime_extensions:
                return True

        return False

    def validate_credentials(self):
        """Ensure Telegram credentials are present."""
        if not all([self.api_id, self.api_hash, self.phone]):
            raise ValueError(
                "Missing required Telegram credentials (TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_PHONE). "
                "Please set them in your .env file."
            )

    def get_telegram_client_kwargs(self) -> dict:
        """Get shared TelegramClient keyword arguments.

        ``flood_sleep_threshold`` (env FLOOD_SLEEP_THRESHOLD, default 60s):
        waits up to this many seconds are auto-slept by Telethon (resilient to
        routine ~30s GetDialogs waits); longer waits raise FloodWaitError, which
        is handled by call_with_flood_retry / iter_messages_with_flood_retry.
        Set 0 to make every wait visible (raises immediately).
        """
        try:
            threshold = int(os.getenv("FLOOD_SLEEP_THRESHOLD", "60"))
        except ValueError:
            threshold = 60
        kwargs: dict = {"flood_sleep_threshold": threshold, **telegram_device_kwargs(self.telegram_device_model)}
        kwargs.update(_telegram_proxy_client_kwargs(self.telegram_proxy))
        return kwargs


def setup_logging(config: Config):
    """
    Configure logging for the application.

    Args:
        config: Configuration object with log level
    """
    logging.basicConfig(
        level=config.log_level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Set Telethon logging to WARNING to reduce noise
    logging.getLogger("telethon").setLevel(logging.WARNING)

    # The effective configuration, now that there are handlers to receive it.
    config.log_summary()


if __name__ == "__main__":
    # Test configuration loading
    try:
        config = Config()
        setup_logging(config)
        logger.info("Configuration test successful")
        logger.info(f"API ID: {config.api_id}")
        logger.info("Phone: %s", "configured" if config.phone else "not set")
        logger.info(f"Schedule: {config.schedule}")
        logger.info(f"Chat types: {config.chat_types}")
    except ValueError as e:
        print(f"Configuration error: {e}")
