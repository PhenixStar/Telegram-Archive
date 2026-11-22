"""
Export backup data for recovery purposes.
Allows exporting messages from database to JSON format with date filtering,
or only the messages that changed since a time (``--changed-since``).

v3.0: Async database operations with SQLAlchemy.
"""

import argparse
import asyncio
import json
import logging
import os
import re
import secrets
import sys
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path

from .config import Config, setup_logging
from .db import DatabaseAdapter, close_database, init_database
from .db.adapter_changes import parse_utc_timestamp

logger = logging.getLogger(__name__)


class BackupExporter:
    """Export backup data for recovery."""

    def __init__(self, db: DatabaseAdapter):
        """
        Initialize exporter.

        Args:
            db: Async database adapter
        """
        self.db = db

    @classmethod
    async def create(cls, config: Config) -> BackupExporter:
        """
        Factory method to create BackupExporter with initialized database.

        Args:
            config: Configuration object

        Returns:
            Initialized BackupExporter instance
        """
        await init_database()
        from .db import get_adapter

        db = await get_adapter()
        return cls(db)

    async def export_to_json(
        self,
        output_file: str,
        chat_id: int | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        changed_since: str | None = None,
    ):
        """
        Export messages to JSON file.

        Each message carries ``media`` (its current media) and ``versions``
        (every earlier text and media the archive kept of it, whatever the
        version's date), read in one snapshot with the messages. The flat
        ``message_versions`` list stays for readers that use it.

        Args:
            output_file: Path to output JSON file
            chat_id: Optional chat ID to filter by
            start_date: Optional start date (YYYY-MM-DD)
            end_date: Optional end date (YYYY-MM-DD)
            changed_since: Optional ISO 8601 timestamp: only messages whose
                archive record changed at or after it (UTC when it has no
                offset) — stored, deleted, edited, media replaced, poll or
                preview state, or reactions
        """
        # Parse before anything else, so a bad bound fails before the export starts.
        try:
            changed_since_dt = parse_utc_timestamp(changed_since) if changed_since is not None else None
        except ValueError:
            raise ValueError(f"Invalid --changed-since timestamp: {changed_since!r}. Use ISO 8601.") from None

        logger.info("Starting export...")

        # Parse dates
        start_dt = datetime.strptime(start_date, "%Y-%m-%d") if start_date else None
        end_dt = datetime.strptime(end_date, "%Y-%m-%d") if end_date else None

        messages, message_versions = await self.db.get_messages_for_backup_export(
            chat_id, start_dt, end_dt, changed_since=changed_since_dt
        )

        # Get chats
        chats = await self.db.get_all_chats()
        chats_dict = {chat["id"]: chat for chat in chats}

        # Build export data
        export_data = {
            "export_date": datetime.now().isoformat(),
            "filters": {
                "chat_id": chat_id,
                "start_date": start_date,
                "end_date": end_date,
                "changed_since": changed_since_dt.isoformat() if changed_since_dt else None,
            },
            "statistics": {
                "total_messages": len(messages),
                "total_chats": len(chats_dict),
                "total_message_versions": len(message_versions),
                "total_kept_versions": sum(len(message["versions"]) for message in messages),
                "total_media": sum(len(message["media"]) for message in messages),
                "total_deleted_messages": sum(1 for message in messages if message.get("is_deleted")),
            },
            "chats": chats,
            "messages": messages,
            "message_versions": message_versions,
        }

        # Write to file
        output_path = Path(output_file)
        output_path.parent.mkdir(parents=True, exist_ok=True)

        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(export_data, f, indent=2, ensure_ascii=False, default=str)

        logger.info(f"Exported {len(messages)} messages to {output_file}")
        logger.info(f"File size: {output_path.stat().st_size / 1024:.2f} KB")

    async def list_chats(self):
        """List all backed up chats."""
        chats = await self.db.get_all_chats()

        print("\n" + "=" * 80)
        print("Backed Up Chats")
        print("=" * 80)
        print(f"{'ID':<15} {'Type':<10} {'Name':<40} {'Last Updated':<20}")
        print("-" * 80)

        for chat in chats:
            chat_id = chat["id"]
            chat_type = chat["type"]
            name = chat.get("title") or f"{chat.get('first_name', '')} {chat.get('last_name', '')}".strip()
            updated_at = chat.get("updated_at")
            if updated_at:
                if hasattr(updated_at, "isoformat"):
                    updated = updated_at.isoformat()[:19]
                else:
                    updated = str(updated_at)[:19]
            else:
                updated = "N/A"

            print(f"{chat_id:<15} {chat_type:<10} {name:<40} {updated:<20}")

        print("=" * 80)
        print(f"Total: {len(chats)} chats\n")

    async def show_statistics(self):
        """Show backup statistics."""
        stats = await self.db.get_statistics()

        print("\n" + "=" * 60)
        print("Backup Statistics")
        print("=" * 60)
        print(f"Total chats:        {stats['chats']}")
        print(f"Total messages:     {stats['messages']}")
        print(f"Media files:        {stats['media_files']}")
        print(f"Total storage:      {stats['total_size_mb']} MB")
        print("=" * 60 + "\n")

    async def close(self):
        """Close database connection."""
        await close_database()


class ExportArgumentError(ValueError):
    """A refused ``export-chat`` argument; the text is printed and the command exits 2."""


def _parse_chat_export_bound(value: str, flag: str, *, end_of_day: bool) -> datetime:
    """An ``export-chat`` date bound as the viewer's export takes it: naive, inclusive.

    ISO 8601; an offset is dropped, as the viewer's ``date_from``/``date_to``
    drop it. A bare date given as ``--to`` means the whole of that day, as the
    viewer's export dialog sends it.
    """
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ExportArgumentError(f"Invalid {flag} date. Use ISO 8601.") from None
    if parsed.tzinfo:
        parsed = parsed.replace(tzinfo=None)
    if end_of_day and len(value) == 10:
        parsed += timedelta(days=1, microseconds=-1)
    return parsed


def parse_chat_export_window(from_date: str | None, to_date: str | None, changed_since: str | None):
    """The window of an ``export-chat`` run (``export_html.ExportWindow``), or ExportArgumentError."""
    from .export_html import ExportWindow

    parsed_from = _parse_chat_export_bound(from_date, "--from", end_of_day=False) if from_date else None
    parsed_to = _parse_chat_export_bound(to_date, "--to", end_of_day=True) if to_date else None
    if parsed_from is not None and parsed_to is not None and parsed_from > parsed_to:
        raise ExportArgumentError("--from must be before --to")
    try:
        parsed_changed_since = parse_utc_timestamp(changed_since) if changed_since is not None else None
    except ValueError:
        raise ExportArgumentError("Invalid --changed-since timestamp. Use ISO 8601.") from None
    return ExportWindow(from_date, to_date, parsed_from, parsed_to, parsed_changed_since)


async def find_export_chats(db: DatabaseAdapter, chat: str) -> list[dict]:
    """The chat rows ``--chat`` names: ``@username`` (any case), else a chat id (marked format)."""
    if chat.startswith("@"):
        username = chat[1:].lower()
        if not username:
            return []
        rows = await db.get_all_chats(search=username)
        ids = [row["id"] for row in rows if (row.get("username") or "").lower() == username]
        found = [await db.get_chat_by_id(chat_id) for chat_id in ids]
        return [row for row in found if row]
    if re.fullmatch(r"-?[0-9]{1,20}", chat):
        row = await db.get_chat_by_id(int(chat))
        return [row] if row else []
    return []


async def _write_atomically(path: Path, pieces: AsyncIterator[bytes], *, force: bool) -> bool:
    """Write ``pieces`` beside ``path``, then move the file into place. False when ``path`` appeared meanwhile.

    A failed or killed run never leaves a half-written file under the final
    name, and never loses the file ``force`` replaces. Without ``force`` an
    existing file is never overwritten, even one created during the run.
    """
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.part")
    # 0o666 under the umask: the mode a plain open() would give the file.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o666)
    try:
        with os.fdopen(fd, "wb") as handle:
            async for piece in pieces:
                handle.write(piece)
        if force:
            os.replace(tmp, path)
            return True
        try:
            os.link(tmp, path)  # fails when the path exists: never overwrite
        except FileExistsError:
            return False
        except OSError:
            # A filesystem without hard links: claim the name atomically, so the
            # replace only ever overwrites the empty placeholder this run created.
            try:
                os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666))
            except FileExistsError:
                return False
            os.replace(tmp, path)
        return True
    finally:
        tmp.unlink(missing_ok=True)


async def export_chat_to_file(db: DatabaseAdapter, args, *, media_root: Path | None, tz) -> int:
    """``export-chat``: write one chat as the viewer's JSON or HTML export does. Returns the exit code.

    0 when written, 2 for a refused argument (bad option, ambiguous chat,
    existing output without ``--force``), 1 when the chat is not found.
    """
    from . import __version__, export_html

    try:
        options = None
        if args.export_format == "html":
            options = export_html.parse_html_options(args.media, args.max_file_mb, "false" if args.no_players else None)
        elif args.media is not None or args.max_file_mb is not None or args.no_players:
            raise ExportArgumentError("--media, --max-file-mb and --no-players apply to --format html only")
        window = parse_chat_export_window(args.from_date, args.to_date, args.changed_since)
    except ValueError as e:
        print(f"Export refused: {e}", file=sys.stderr)
        return 2
    if args.output == "-" and options is not None:
        print("Export refused: --output - writes JSON only; give a file name for --format html", file=sys.stderr)
        return 2

    matches = await find_export_chats(db, args.chat)
    if not matches:
        print("Chat not found.", file=sys.stderr)
        return 1
    if len(matches) > 1:
        print("Export refused: more than one chat holds that username; pass the chat id.", file=sys.stderr)
        return 2
    chat = matches[0]

    if options is None:
        pieces = (piece.encode("utf-8") async for piece in export_html.iter_chat_json(db, chat, window))
    else:
        pieces = export_html.iter_chat_html_zip(
            db, chat, options, window, media_root=media_root, tz=tz, version=__version__
        )

    if args.output == "-":
        async for piece in pieces:
            sys.stdout.buffer.write(piece)
        sys.stdout.buffer.flush()
        return 0

    _chat_name, safe_name = export_html.export_names(chat)
    extension = "zip" if options is not None else "json"
    path = Path(args.output) if args.output else Path.cwd() / f"{safe_name}_export.{extension}"
    refused = f"Export refused: {path} exists; pass --force to replace it."
    if not args.force and os.path.lexists(path):
        print(refused, file=sys.stderr)
        return 2
    if not await _write_atomically(path, pieces, force=args.force):
        print(refused, file=sys.stderr)
        return 2
    print(f"Exported to {path}", file=sys.stderr)
    return 0


async def run_export_chat(args) -> int:
    """Run ``export-chat`` against the configured archive. 1 when the export fails."""
    from .export_html import export_timezone

    try:
        config = Config()
        setup_logging(config)
        media_root = Path(config.media_path).resolve() if os.path.exists(config.media_path) else None
        await init_database()
        from .db import get_adapter

        db = await get_adapter()
        try:
            return await export_chat_to_file(
                db, args, media_root=media_root, tz=export_timezone(config.viewer_timezone)
            )
        finally:
            await close_database()
    except Exception as e:
        # The type only: a driver or filesystem error can quote a path or a row.
        print(f"Export failed: {type(e).__name__}", file=sys.stderr)
        return 1


async def async_main():
    """Async main entry point."""
    parser = argparse.ArgumentParser(description="Export Telegram backup data for recovery")

    subparsers = parser.add_subparsers(dest="command", help="Command to execute")

    # Export command
    export_parser = subparsers.add_parser("export", help="Export messages to JSON")
    export_parser.add_argument("-o", "--output", required=True, help="Output JSON file path")
    export_parser.add_argument("-c", "--chat-id", type=int, help="Filter by chat ID")
    export_parser.add_argument("-s", "--start-date", help="Start date (YYYY-MM-DD)")
    export_parser.add_argument("-e", "--end-date", help="End date (YYYY-MM-DD)")
    export_parser.add_argument(
        "--changed-since",
        metavar="TIMESTAMP",
        help="Only messages whose archive record changed at or after this ISO 8601 time (UTC without an offset)",
    )

    # List chats command
    subparsers.add_parser("list-chats", help="List all backed up chats")

    # Statistics command
    subparsers.add_parser("stats", help="Show backup statistics")

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        return 0

    try:
        # Load configuration
        config = Config()
        setup_logging(config)

        exporter = await BackupExporter.create(config)

        try:
            if args.command == "export":
                await exporter.export_to_json(
                    args.output, args.chat_id, args.start_date, args.end_date, args.changed_since
                )
            elif args.command == "list-chats":
                await exporter.list_chats()
            elif args.command == "stats":
                await exporter.show_statistics()
        finally:
            await exporter.close()

    except Exception as e:
        logger.error(f"Export failed: {e}", exc_info=True)
        return 1

    return 0


def main():
    """Main entry point."""
    return asyncio.run(async_main())


if __name__ == "__main__":
    exit(main())
