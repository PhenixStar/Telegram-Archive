"""Data extraction mixin for TelegramBackup."""

import logging
import os
import re

from telethon.tl.types import (
    Channel,
    Chat,
    Message,
    MessageActionChannelMigrateFrom,
    MessageActionChatMigrateTo,
    MessageMediaPoll,
    PeerChannel,
    PeerChat,
    PeerUser,
    TextWithEntities,
    User,
)
from telethon.utils import get_peer_id

from .db.adapter_media import MEDIA_REPLACED, MEDIA_SUPERSEDED
from .map_preview import fetch_map_preview, map_point, map_preview_stem, map_previews_on_capture
from .message_utils import (
    MAP_NOT_SERVED_REASON,
    MAP_PREVIEW_TYPES,
    account_deleted,
    extract_extended_media_details,
    extract_poll_state,
    extract_webpage_preview,
    is_map_preview_name,
    media_file_id,
    media_read_date,
    message_edit_hide,
    message_seen_at,
    sender_display_name,
    serialize_message_entity,
    utcnow_naive,
)
from .rich_message import render_rich_message, rich_message_of, rich_message_payload
from .telegram_stall_guard import TELEGRAM_CALL_TIMEOUT_SECONDS, with_call_timeout

logger = logging.getLogger(__name__)


def _service_action_type(action: object) -> str:
    """Normalize a Telethon ``MessageAction`` class name to snake_case.

    ``MessageActionTopicCreate`` -> ``"topic_create"``,
    ``MessageActionChatEditTitle`` -> ``"chat_edit_title"``.
    """
    name = type(action).__name__.removeprefix("MessageAction")
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _entity_photo_id(entity: object) -> int | None:
    """Photo id of a user/chat/channel's current profile photo, None when it has none."""
    photo = getattr(entity, "photo", None)
    if photo is None or type(photo).__name__ in ("ChatPhotoEmpty", "UserProfilePhotoEmpty"):
        return None
    photo_id = getattr(photo, "photo_id", None)
    return photo_id if isinstance(photo_id, int) else None


class BackupExtractionMixin:
    """Extract/transform data from Telethon objects into DB-ready dicts."""

    def _get_marked_id(self, entity) -> int:
        """
        Get the marked ID for an entity (with -100 prefix for channels/supergroups).

        Telegram uses different ID formats:
        - Users: positive ID (e.g., 123456789)
        - Basic groups (Chat): negative ID (e.g., -123456789)
        - Supergroups/Channels: marked with -100 prefix (e.g., -1001234567890)

        This ensures IDs match what users see in Telegram and configure in env vars.
        """
        return get_peer_id(entity)

    def _extract_forward_from_id(self, message: Message) -> int | None:
        """
        Extract forward sender ID safely handling different Peer types.

        Args:
            message: Message object

        Returns:
            ID of the forward sender or None
        """
        if not message.fwd_from or not message.fwd_from.from_id:
            return None

        peer = message.fwd_from.from_id

        # The MARKED id (user_id, -chat_id, -100<channel_id>): the convention every
        # other stored id follows and the one the owner can look up. The raw
        # channel/chat id landed in the user-id number space, indistinguishable
        # from a forward by a user.
        try:
            return get_peer_id(peer)
        except TypeError:
            return None

    def _extract_fwd_from(self, message: Message) -> dict | None:
        """Build the raw_data.fwd_from provenance dict for a forward (#400).

        Structural fields read straight off ``message.fwd_from`` — unlike the
        ``forward_from_name`` resolution done by ``_resolve_forward_source_name``,
        none of this costs an API call. Keys absent on this particular forward
        are omitted rather than stored as null, per the wave-2 capture contract.
        """
        fwd = message.fwd_from
        data: dict[str, object] = {}

        from_id = self._extract_forward_from_id(message)
        if from_id is not None:
            data["from_id"] = from_id
        if fwd.from_name:
            data["from_name"] = fwd.from_name
        if fwd.channel_post is not None:
            data["channel_post"] = fwd.channel_post
        if fwd.post_author:
            data["post_author"] = fwd.post_author
        if fwd.date is not None:
            data["date"] = fwd.date.isoformat()
        saved_from_peer = getattr(fwd, "saved_from_peer", None)
        if saved_from_peer is not None:
            try:
                data["saved_from_peer"] = get_peer_id(saved_from_peer)
            except (TypeError, ValueError):
                pass

        return data or None

    async def _resolve_forward_source_name(self, message: Message) -> str | None:
        """Resolve a forward's source display name with minimal API cost (#383).

        Order: the message's own ``from_name`` (set for hidden/deleted
        accounts, no lookup needed) -> our local users/chats tables -> at
        most one ``get_entity`` call per distinct source for the lifetime of
        this backup run. A source that can't be resolved is remembered in a
        negative cache, so a forward-heavy channel doesn't retry the same
        failing (and FloodWait-risky) lookup on every message.
        """
        fwd = message.fwd_from
        if fwd.from_name:
            return fwd.from_name
        peer = fwd.from_id
        if peer is None:
            return None

        # Lazily attached per-run caches: TelegramBackup is instantiated once
        # per backup_all()/fill_gaps() run (see connection.py's run_backup),
        # so plain instance attributes are already scoped to "this run"
        # without needing a constructor change in the file the lead owns.
        if not hasattr(self, "_fwd_source_name_cache"):
            self._fwd_source_name_cache: dict[int, str] = {}
            self._fwd_source_unresolved: set[int] = set()

        try:
            marked_id = get_peer_id(peer)
        except (TypeError, ValueError):
            return None

        if marked_id in self._fwd_source_name_cache:
            return self._fwd_source_name_cache[marked_id]
        if marked_id in self._fwd_source_unresolved:
            return None

        name = await self._lookup_forward_source_locally(peer)
        if name is None:
            name = await self._lookup_forward_source_via_api(peer)

        if name:
            self._fwd_source_name_cache[marked_id] = name
        else:
            self._fwd_source_unresolved.add(marked_id)
        return name

    async def _lookup_forward_source_locally(self, peer) -> str | None:
        """Look up a forward source's name in our own users/chats tables.

        Costs a local DB read, not a Telegram API call, so it's safe to try
        for every distinct source instead of budgeting it like get_entity.
        Neither lookup carries ``@retry_on_locked``, and unlike the previous
        code (whose only I/O here was a `get_entity` wrapped in `except
        Exception: pass`), a raised error must not escape into
        `_process_message` — that would abort the whole dialog per the wave-2
        isolation design note, over a lookup that's meant to be an
        optimization, not a hard dependency. A DB error here just means "try
        the API instead," same as "not found locally."
        """
        try:
            if isinstance(peer, PeerUser):
                user = await self.db.get_user_by_id(peer.user_id)
                if not user:
                    return None
                name = " ".join(part for part in (user.get("first_name"), user.get("last_name")) if part)
                return name.strip() or user.get("username") or None
            if isinstance(peer, (PeerChannel, PeerChat)):
                chat = await self.db.get_chat_by_id(get_peer_id(peer))
                if not chat:
                    return None
                return chat.get("title") or chat.get("username") or None
        except Exception as e:
            logger.debug(f"Local forward-source lookup failed, falling back to API: {type(e).__name__}: {e}")
            return None
        return None

    async def _lookup_forward_source_via_api(self, peer) -> str | None:
        """Resolve a forward source's name via a single Telegram API call.

        Only reached once per distinct source per run (see
        ``_resolve_forward_source_name``'s caches).
        """
        try:
            entity = await with_call_timeout(self.client.get_entity(peer), TELEGRAM_CALL_TIMEOUT_SECONDS)
        except Exception:
            # Can't resolve - will fall back to ID in viewer
            return None
        if hasattr(entity, "title"):
            return entity.title
        if hasattr(entity, "first_name"):
            name = entity.first_name or ""
            if entity.last_name:
                name += " " + entity.last_name
            return name.strip() or None
        return None

    def _extract_entity(self, entity: object) -> dict:
        """Convert one Telethon ``MessageEntity`` to the raw_data.entities shape (#402)."""
        return serialize_message_entity(entity)

    def _text_with_entities_to_string(self, text_obj) -> str:
        """
        Convert TextWithEntities or string to a plain string.

        Args:
            text_obj: TextWithEntities object or string

        Returns:
            Plain string representation
        """
        if text_obj is None:
            return ""
        if isinstance(text_obj, str):
            return text_obj
        if isinstance(text_obj, TextWithEntities):
            # Extract the text from TextWithEntities
            return text_obj.text if hasattr(text_obj, "text") else str(text_obj)
        # Fallback for any other type
        return str(text_obj)

    async def _process_message(self, message: Message, chat_id: int) -> dict:
        """
        Process and save a single message.

        Args:
            message: Message object from Telegram
            chat_id: Chat identifier
        """
        # Scheduled sweeps snapshot only sender entities already attached by
        # Telethon; resolving a missing sender here would add one API request per
        # message and create avoidable flood risk on large histories.
        sender = message.sender

        # Save sender information if available
        if sender:
            sender_data = self._extract_user_data(sender)
            if sender_data:
                await self.db.upsert_user(sender_data)

        # Extract message data
        # v6.0.0: media_type, media_id, media_path removed - media stored in separate table
        # v6.2.0: reply_to_top_id added for forum topic threading
        reply_to_top_id = None
        if message.reply_to and getattr(message.reply_to, "forum_topic", False):
            reply_to_top_id = getattr(message.reply_to, "reply_to_top_id", None)
            # If reply_to_top_id is not set but it's a forum topic, use reply_to_msg_id
            if reply_to_top_id is None:
                reply_to_top_id = getattr(message.reply_to, "reply_to_msg_id", None)

        message_data = {
            "id": message.id,
            "chat_id": chat_id,
            "sender_id": message.sender_id,
            "sender_name": sender_display_name(sender),
            "date": message.date,
            "text": message.text or "",
            "reply_to_msg_id": message.reply_to_msg_id,
            "reply_to_top_id": reply_to_top_id,
            "reply_to_text": None,
            "forward_from_id": self._extract_forward_from_id(message),
            "edit_date": message.edit_date,
            "edit_hide": message_edit_hide(message),
            "raw_data": {},
            "is_outgoing": 1 if message.out else 0,
            "is_pinned": 1 if getattr(message, "pinned", False) else 0,
            # A read from Telegram: when the listener stored a newer edit while
            # this batch was pending, the upsert keeps this text as a version.
            "keeps_older_text": True,
            # The path named on any version this read writes.
            "version_source": "backup",
        }

        # Preserve service-action metadata (e.g. forum topic creations and
        # renames) so historical backfills keep parity with the listener's
        # raw_data convention (service_type / action_type, since v6.0.0).
        # Without this, service events are stored with empty text and no
        # marker, so the viewer renders them as blank regular bubbles and the
        # payload is irrecoverable once the history is archived.
        action = getattr(message, "action", None)
        if action is not None:
            message_data["raw_data"]["service_type"] = "service"
            message_data["raw_data"]["action_type"] = _service_action_type(action)
            action_title = getattr(action, "title", None)
            if action_title is not None:
                message_data["raw_data"]["new_title"] = self._text_with_entities_to_string(action_title)

            # Group ↔ supergroup migration pointers (#228). MessageActionChatMigrateTo
            # carries only ``.channel_id`` (no ``.title``), so the new supergroup id
            # would otherwise be silently dropped; persist it in marked form so a
            # later sweep can reconcile scope even if the migration happened while
            # the archiver was offline. The reverse marker records the old group id.
            if isinstance(action, MessageActionChatMigrateTo):
                message_data["raw_data"]["migrate_to_id"] = get_peer_id(PeerChannel(action.channel_id))
            elif isinstance(action, MessageActionChannelMigrateFrom):
                message_data["raw_data"]["migrate_from_id"] = get_peer_id(PeerChat(action.chat_id))

        # Capture grouped_id for album detection (multiple photos/videos sent together)
        if message.grouped_id:
            message_data["raw_data"]["grouped_id"] = str(message.grouped_id)

        # Capture forwarded message info: sender name (#383 cache, minimizes
        # FloodWait-risky get_entity calls) plus raw provenance (#400).
        if message.fwd_from:
            forward_name = await self._resolve_forward_source_name(message)
            if forward_name:
                message_data["raw_data"]["forward_from_name"] = forward_name
            fwd_from_data = self._extract_fwd_from(message)
            if fwd_from_data:
                message_data["raw_data"]["fwd_from"] = fwd_from_data

        # Capture channel post author (signature) if available
        if hasattr(message, "post_author") and message.post_author:
            message_data["raw_data"]["post_author"] = message.post_author

        # Get quoted-reply excerpt if the sender selected specific text to
        # quote (#362). ``message.reply_to`` is a ``MessageReplyHeader``,
        # which has no ``.message`` attribute — the previous
        # ``hasattr(reply_msg, "message")`` check could therefore never be
        # true, and quote excerpts were silently dropped. A plain reply with
        # no explicit quote leaves ``quote_text`` unset; Telegram does not
        # backfill it with the full replied-to message text.
        if message.reply_to_msg_id and message.reply_to:
            quote_text = getattr(message.reply_to, "quote_text", None)
            if quote_text:
                # Truncate to first 100 chars like Telegram does
                message_data["reply_to_text"] = quote_text[:100]

        # Capture formatting entities (bold/italic/links/spoilers/code/etc.)
        # for later rendering (#402). Entity offsets are UTF-16 code units
        # into ``message.raw_text`` (the unmodified server text), NOT the
        # markdown-rendered ``text`` column set above, so raw_text is stored
        # alongside the entities rather than changing what ``text`` means.
        if message.entities:
            message_data["raw_data"]["raw_text"] = message.raw_text
            message_data["raw_data"]["entities"] = [self._extract_entity(entity) for entity in message.entities]

        # Rich Text Editor messages (upstream #471): the wire text is empty and the
        # content is a block tree. Render it into the same text + raw_text/entities
        # contract as any formatted message, and keep the tree itself.
        rich = rich_message_of(message)
        if rich is not None:
            rich_text, rich_entities = render_rich_message(rich)
            message_data["text"] = rich_text
            message_data["raw_data"]["raw_text"] = rich_text
            if rich_entities:
                message_data["raw_data"]["entities"] = rich_entities
            message_data["raw_data"]["rich_message"] = rich_message_payload(rich)
        # An empty list says "no formatting", so a later edit that only adds
        # some is an edit; an absent key (a row from an older release) is unknown.
        message_data["raw_data"].setdefault("entities", [])

        # Handle media
        if message.media:
            # Link-preview cards (#323): pure metadata Telegram already
            # resolved when the message was sent, so this always runs here
            # regardless of the poll/download branch below. It's a no-op for
            # any non-webpage media — _process_media/_get_media_type already
            # treat MessageMediaWebPage as an unrecognized media type.
            webpage_preview = extract_webpage_preview(message)
            if webpage_preview:
                message_data["raw_data"]["webpage"] = webpage_preview

            # Venue, dice, invoice, story, giveaway, giveaway results, live
            # location, game and unsupported media (#401). None of these is a
            # downloadable file, and _get_media_type does not recognise them, so
            # the message was stored with no text and no media row and the viewer
            # showed an empty bubble where the official apps show a placeholder.
            # Stored in raw_data like polls already are, so the viewer can render
            # a typed chip without a media row that would look like a pending
            # download.
            extended_media = extract_extended_media_details(message.media, seen_at=message_seen_at(message))
            extended_kind = None
            if extended_media is not None:
                extended_kind, extended_details = extended_media
                message_data["raw_data"][extended_kind] = extended_details

            # Handle Polls specially (store structure in raw_data, do not download)
            # v6.0.0: Poll type is detected by presence of raw_data['poll']
            if isinstance(message.media, MessageMediaPoll):
                message_data["raw_data"]["poll"] = extract_poll_state(message.media.poll, message.media.results)

            elif extended_kind in MAP_PREVIEW_TYPES and self.config.should_download_media_for_chat(chat_id):
                # A location, a venue or a live location has no file to
                # download: its payload is in raw_data above. Its media row holds
                # the map picture Telegram draws for the point, when there is one.
                media_result = await self._location_media_row(message, chat_id, extended_kind)
                if media_result:
                    message_data["_media_data"] = media_result

            elif extended_kind == "contact" and self.config.should_download_media_for_chat(chat_id):
                # A shared contact is its payload (raw_data above). Telethon would
                # "download" it as a vCard file beside the chat's media; the row
                # stays metadata-only instead, as for every other payload kind.
                message_data["_media_data"] = {
                    "id": f"{chat_id}_{message.id}_contact",
                    "type": "contact",
                    "message_id": message.id,
                    "chat_id": chat_id,
                    "downloaded": False,
                }

            elif self.config.should_download_media_for_chat(chat_id):
                # v6.0.0: Download media and store data for later insertion
                # (media is inserted AFTER message to satisfy FK constraint)
                # An edit can replace the photo or file. The old media is kept
                # as a version before the new one is downloaded into its row,
                # so the old file is never overwritten in place.
                telegram_file_id = media_file_id(message.media)
                outcome = await self.db.reconcile_replaced_media(
                    chat_id,
                    message.id,
                    self._get_media_type(message.media),
                    telegram_file_id,
                    source="backup",
                    edit_date=message.edit_date,
                    edit_hide=message_edit_hide(message),
                )
                replaced = outcome == MEDIA_REPLACED
                media_result = None
                if outcome == MEDIA_SUPERSEDED:
                    # The archive records another file for this message and the
                    # read shows no edit that replaced it (a hidden edit, or one
                    # missed between reads). Its file would be written nowhere,
                    # and it must not be kept as an earlier version: it may be
                    # the file Telegram serves now. Nothing is downloaded.
                    self._count_superseded_media_skip()
                else:
                    media_result = await self._process_media(message, chat_id)
                if media_result:
                    # The file's identity, so the write lands only where this
                    # file belongs (insert_media), and the date and path to keep
                    # it under when another writer stored other media first.
                    media_result.setdefault("telegram_file_id", telegram_file_id)
                    media_result.setdefault("version_date", media_read_date(message))
                    media_result.setdefault("version_source", "backup")
                    message_data["_media_data"] = media_result
                if replaced:
                    # This read's edit replaced the media: the upsert takes its
                    # edit_date even when the caption stayed the same.
                    message_data["media_replaced"] = True

        # Extract reactions if available
        reactions_data = []
        if hasattr(message, "reactions") and message.reactions:
            try:
                # Check if reactions.results exists (MessageReactions object)
                if hasattr(message.reactions, "results") and message.reactions.results:
                    for reaction in message.reactions.results:
                        emoji = reaction.reaction
                        # Handle both emoji strings and ReactionEmoji objects
                        if hasattr(emoji, "emoticon"):
                            emoji_str = emoji.emoticon
                        elif hasattr(emoji, "document_id"):
                            # Custom emoji (animated sticker) - use document_id as identifier
                            emoji_str = f"custom_{emoji.document_id}"
                        else:
                            emoji_str = str(emoji)

                        # Get user IDs who reacted (if available)
                        user_ids = []
                        if hasattr(reaction, "recent_reactions") and reaction.recent_reactions:
                            for recent in reaction.recent_reactions:
                                if hasattr(recent, "peer_id"):
                                    peer = recent.peer_id
                                    if hasattr(peer, "user_id"):
                                        user_ids.append(peer.user_id)
                                    elif hasattr(peer, "channel_id"):
                                        user_ids.append(peer.channel_id)

                        reactions_data.append({"emoji": emoji_str, "count": reaction.count, "user_ids": user_ids})

                    if reactions_data:
                        logger.debug(f"Extracted {len(reactions_data)} reactions for message {message.id}")
            except Exception as e:
                logger.warning(f"Error extracting reactions for message {message.id}: {e}")
                import traceback

                logger.debug(traceback.format_exc())

        # Store reactions separately (will be called after message is inserted)
        message_data["reactions"] = reactions_data

        # Return message data for batch processing
        return message_data

    def _count_superseded_media_skip(self) -> None:
        """Count a download skipped because the archive holds other media for the message.

        Counts only, never chat or message ids. ``superseded_media_skipped``
        runs for the life of this instance.
        """
        self.superseded_media_skipped = getattr(self, "superseded_media_skipped", 0) + 1
        logger.debug(
            "Media not downloaded: the archive holds other media for the message and the read shows "
            "no edit that replaced it (%d so far)",
            self.superseded_media_skipped,
        )

    async def _location_media_row(self, message: Message, chat_id: int, kind: str) -> dict | None:
        """The media row of a location, a venue or a live location, or None to write none.

        A plain location keeps the metadata-only row it always had; a venue
        and a live location get a row only to hold a map picture or the mark
        that Telegram serves none (``MAP_NOT_SERVED_REASON``). The picture is
        fetched (``_map_preview``) only with FETCH_MAP_PREVIEWS on; otherwise
        ``backfill-payloads`` fetches it. A row that already holds its picture
        is not written again (None), so a re-read never drops it; a live
        location that moved gets the picture of its new point, and the earlier
        picture stays on disk.
        """
        media_id = f"{chat_id}_{message.id}_{kind}"
        row = {"id": media_id, "type": kind, "message_id": message.id, "chat_id": chat_id, "downloaded": False}
        existing = await self.db.get_media_for_message(chat_id, message.id)
        if isinstance(existing, dict) and existing.get("type") == kind:
            stored = existing.get("file_path")
            if is_map_preview_name(stored):
                if not self._live_point_moved(message.media, kind, stored):
                    return None
            elif kind != "geo":
                # A venue or live location row is a picture or a not-served mark:
                # without a fetch there is nothing new to write on it.
                if not map_previews_on_capture():
                    return None
        if not map_previews_on_capture():
            return row if kind == "geo" else None
        result = await self._map_preview(message.media, chat_id)
        status = result.get("status")
        if status == "saved":
            row.update(
                {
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
            return row
        if status in ("not_served", "no_point"):
            row["skip_reason"] = MAP_NOT_SERVED_REASON
            return row
        # An error or a paused run: a venue or live location keeps no row, so
        # backfill-payloads lists it again.
        return row if kind == "geo" else None

    @staticmethod
    def _live_point_moved(media: object, kind: str, stored_path: str) -> bool:
        """True when a live location now shows another point than its stored picture."""
        if kind != "geo_live":
            return False
        point = map_point(media)
        if point is None:
            return False
        stem, _extension = os.path.splitext(os.path.basename(stored_path))
        return map_preview_stem(point[0], point[1]) != stem

    async def _map_preview(self, media: object, chat_id: int) -> dict:
        """``fetch_map_preview`` for one location, until a FloodWait pauses map pictures for this run.

        A FloodWait longer than FLOOD_SLEEP_THRESHOLD stops the pictures for the
        rest of the run, so a backup never stalls on maps; the rows get their
        picture from ``backfill-payloads`` later.
        """
        if getattr(self, "_map_previews_paused", False):
            return {"status": "paused"}
        try:
            threshold = int(os.getenv("FLOOD_SLEEP_THRESHOLD", "60"))
        except ValueError:
            threshold = 60
        result = await fetch_map_preview(
            self.client,
            media,
            os.path.join(self.config.media_path, str(chat_id)),
            flood_sleep_threshold=max(threshold, 0),
        )
        if result.get("status") == "flood":
            self._map_previews_paused = True
            logger.warning(
                f"Map pictures paused for this run after a FloodWait of {result.get('seconds', 0)}s; "
                "backfill-payloads fetches the rest"
            )
        return result

    def _extract_chat_data(self, entity, is_archived: bool = False) -> dict:
        """Extract chat data from entity.

        Args:
            entity: Telegram entity (User, Chat, Channel)
            is_archived: Whether this chat is from the archived folder
        """
        # Use marked ID (with -100 prefix for channels/supergroups) for consistency
        chat_data = {"id": self._get_marked_id(entity)}

        if isinstance(entity, User):
            chat_data["type"] = "private"
            chat_data["first_name"] = entity.first_name
            chat_data["last_name"] = entity.last_name
            chat_data["username"] = entity.username
            chat_data["phone"] = entity.phone
            # A deleted account comes back with no names; the flag records the
            # deletion and keeps the names the archive already has.
            chat_data["account_deleted"] = account_deleted(entity)
        elif isinstance(entity, Chat):
            chat_data["type"] = "group"
            chat_data["title"] = entity.title
            chat_data["participants_count"] = entity.participants_count
        elif isinstance(entity, Channel):
            chat_data["type"] = "channel" if not entity.megagroup else "group"
            chat_data["title"] = entity.title
            chat_data["username"] = entity.username
            # v6.2.0: Detect forum-enabled chats
            if getattr(entity, "forum", False):
                chat_data["is_forum"] = 1

        # v6.2.0: Track archived status (always set explicitly)
        chat_data["is_archived"] = 1 if is_archived else 0

        # Profile photo currently seen (018): the viewer serves this file and
        # upsert_chat records every change in avatar_history. A "min" entity
        # omits fields like the photo, so it says nothing about a removal.
        if hasattr(entity, "photo") and not getattr(entity, "min", False):
            chat_data["avatar_photo_id"] = _entity_photo_id(entity)

        return chat_data

    def _extract_user_data(self, user) -> dict | None:
        """Extract user data from user entity."""
        if not isinstance(user, User):
            return None

        return {
            "id": user.id,
            "username": user.username,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "phone": user.phone,
            "is_bot": user.bot,
            "account_deleted": account_deleted(user),
        }

    def _get_chat_name(self, entity) -> str:
        """Get a readable name for a chat."""
        if isinstance(entity, User):
            name = entity.first_name or ""
            if entity.last_name:
                name += f" {entity.last_name}"
            if entity.username:
                name += f" (@{entity.username})"
            return name or f"User {entity.id}"
        elif isinstance(entity, (Chat, Channel)):
            return entity.title or f"Chat {entity.id}"
        return f"Unknown {entity.id}"
