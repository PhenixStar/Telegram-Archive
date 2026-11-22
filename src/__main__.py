"""
Unified CLI entry point for Telegram Archive.

Provides a single interface for all backup operations including authentication,
backup execution, scheduling, and data export.
"""

import argparse
import asyncio
import os
import sys
from pathlib import Path


def create_parser() -> argparse.ArgumentParser:
    """Create the main argument parser with all subcommands."""
    parser = argparse.ArgumentParser(
        prog="telegram-archive",
        description="Telegram Archive - Automated Telegram Backup",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
GETTING STARTED:

  1. First time setup (authenticate with Telegram):
     telegram-archive auth
     telegram-archive auth --qr      # When the code never arrives

  2. Run backup:
     telegram-archive backup       # One-time manual backup
     telegram-archive schedule     # Continuous scheduled backups (recommended)

  3. View and export data:
     telegram-archive list-chats   # List all backed up chats
     telegram-archive stats        # Show backup statistics
     telegram-archive status       # Is the archive healthy? (exit code 1 if not)
     telegram-archive check-media  # Any media file missing? (--repair fixes them)
     telegram-archive export -o file.json  # Export to JSON
     telegram-archive export-chat --chat @name --format html --media photo,video  # One chat, as the viewer exports it

  4. Import Telegram Desktop exports:
     telegram-archive import -p /path/to/export              # JSON (full account export)
     telegram-archive import -p /path/to/export -c -1001234567890 --merge
     telegram-archive import -p /path/to/chat_folder -c 123  # HTML (per-chat export)

  5. Maintenance (explicit, never run automatically):
     telegram-archive backfill-details           # Dry run: edit flags older releases lacked
     telegram-archive backfill-details --apply   # Fill them
     telegram-archive backfill-payloads          # Dry run: old locations/contacts, map pictures
     telegram-archive backfill-payloads --apply  # Fill them

LOCAL DEVELOPMENT:

  Use --data-dir to specify an alternative data location (default: /data):
    telegram-archive --data-dir ./data list-chats
    telegram-archive --data-dir ~/telegram-data backup

  Or use the Python module directly:
    python -m src --data-dir ./data list-chats

DOCKER USAGE:

  Authentication (first time only):
    docker run -it --rm --env-file .env \\
      -v ./data:/data \\
      drumsergio/telegram-archive:<version> \\
      python -m src auth

  Start scheduled backups:
    docker run -d --env-file .env \\
      -v ./data:/data \\
      drumsergio/telegram-archive:<version> \\
      python -m src schedule

For more information, visit: https://github.com/GeiserX/Telegram-Archive
""",
    )

    # Add top-level options (before subcommands)
    parser.add_argument(
        "--data-dir", metavar="PATH", help="Base data directory (default: /data). Sets BACKUP_PATH to PATH/backups"
    )

    subparsers = parser.add_subparsers(dest="command", help="Command to execute", metavar="<command>")

    # Auth command
    auth_parser = subparsers.add_parser(
        "auth",
        help="Authenticate with Telegram (interactive)",
        description="Set up Telegram authentication. Creates a session file for future use.",
    )
    auth_parser.add_argument(
        "--qr",
        action="store_true",
        help="Log in by scanning a QR code from a Telegram app that is already logged in, instead of typing a code",
    )

    # Backup command
    backup_parser = subparsers.add_parser(
        "backup", help="Run backup once", description="Execute a one-time backup of all configured chats."
    )

    # Schedule command
    schedule_parser = subparsers.add_parser(
        "schedule",
        help="Run scheduled backups (default for Docker)",
        description="Start the backup scheduler. Runs backups according to SCHEDULE env variable.",
    )

    # Export command
    export_parser = subparsers.add_parser(
        "export",
        help="Export messages to JSON",
        description="Export backup data to JSON format with optional filtering.",
    )
    export_parser.add_argument("-o", "--output", required=True, help="Output JSON file path")
    export_parser.add_argument("-c", "--chat-id", type=int, help="Filter by specific chat ID")
    export_parser.add_argument("-s", "--start-date", help="Start date (YYYY-MM-DD)")
    export_parser.add_argument("-e", "--end-date", help="End date (YYYY-MM-DD)")
    export_parser.add_argument(
        "--changed-since",
        metavar="TIMESTAMP",
        help="Only messages whose archive record changed at or after this ISO 8601 time (UTC without an offset)",
    )

    # Export one chat as the viewer's Export does (JSON or the offline HTML ZIP)
    export_chat_parser = subparsers.add_parser(
        "export-chat",
        help="Export one chat as JSON or as HTML pages in a ZIP, the same file the viewer's export downloads",
        description=(
            "Export one chat to a file without the web viewer: JSON (the same bytes as the viewer's JSON "
            "export) or HTML pages in a ZIP that open offline (the same pages and files as the viewer's "
            "HTML export). Media files are read from the archive's media folder (BACKUP_PATH/media). "
            "The file is written to the current directory under the name the viewer's download has, "
            "and an existing file is never replaced unless --force is given. Exit code 2 for a refused "
            "argument, 1 when the chat is not found or the export fails."
        ),
    )
    export_chat_parser.add_argument(
        "--chat",
        required=True,
        metavar="CHAT",
        help="The chat: its id (marked format, e.g. -1001234567890) or @username. "
        "Write --chat=-100... for an id that starts with '-'",
    )
    export_chat_parser.add_argument(
        "--format", dest="export_format", choices=("json", "html"), default="json", help="json (default) or html"
    )
    export_chat_parser.add_argument(
        "--media",
        metavar="KINDS",
        help="HTML only: the media kinds to copy, comma separated (photo,video,voice,video_note,gif,sticker,file); "
        "none when absent",
    )
    export_chat_parser.add_argument(
        "--max-file-mb", metavar="N", help="HTML only: leave out any file over N MB (1 to 3900, default 50)"
    )
    export_chat_parser.add_argument(
        "--no-players",
        action="store_true",
        help="HTML only: show audio and video as file cards instead of players in the page",
    )
    export_chat_parser.add_argument("--from", dest="from_date", metavar="DATE", help="First day (ISO 8601), included")
    export_chat_parser.add_argument(
        "--to", dest="to_date", metavar="DATE", help="Last day (ISO 8601), included; a bare date includes that whole day"
    )
    export_chat_parser.add_argument(
        "--changed-since",
        metavar="TIMESTAMP",
        help="Only messages whose archive record changed at or after this ISO 8601 time (UTC without an offset)",
    )
    export_chat_parser.add_argument(
        "-o",
        "--output",
        metavar="PATH",
        help="Where to write the file (default: <chat name>_export.json or .zip in the current directory); "
        "'-' writes JSON to standard output",
    )
    export_chat_parser.add_argument("--force", action="store_true", help="Replace the output file if it exists")

    # Stats command
    stats_parser = subparsers.add_parser(
        "stats",
        help="Show backup statistics",
        description="Display statistics about backed up chats, messages, and media.",
    )

    # Status command
    status_parser = subparsers.add_parser(
        "status",
        help="Show whether the archive is healthy (exit code 1 if not)",
        description=(
            "Report the last backup run, the listener state, archive counts and the "
            "database size, straight from the database (no Telegram login). Exits 1 "
            "when no backup has run, the last backup did not finish, the schedule "
            "has missed a run, ENABLE_LISTENER is on and the listener is not running, "
            "or the database cannot be read."
        ),
    )
    status_parser.add_argument("--json", action="store_true", help="Print the status as JSON")

    # Check-media command
    check_media_parser = subparsers.add_parser(
        "check-media",
        help="Find media files that are missing or behind a broken link, and repair them with --repair",
        description=(
            "Check every downloaded media row: is its file where the row says? A missing "
            "file is looked for on disk (under its name in _shared, in the chat's other "
            "id-form folder, or at another row with the same content hash). With --repair "
            "a copy found on disk is put back, never replacing anything, and a file with "
            "no copy is marked not downloaded (keeping its path) so the next backup with "
            "VERIFY_MEDIA=true fetches it from Telegram again. Without --repair nothing is "
            "changed. Exit code 1 when the dry run finds a file missing, or a repair fails."
        ),
    )
    check_media_parser.add_argument(
        "--repair", action="store_true", help="Restore files from copies on disk and mark the rest to download again"
    )
    check_media_parser.add_argument("-c", "--chat-id", type=int, help="Only this chat (default: every chat)")

    # List chats command
    list_parser = subparsers.add_parser(
        "list-chats", help="List all backed up chats", description="Show a table of all chats in the backup database."
    )

    # Import command
    import_parser = subparsers.add_parser(
        "import",
        help="Import Telegram Desktop chat export",
        description=(
            "Import a Telegram Desktop chat export into the database. "
            "Supports both JSON format (result.json from Settings > Advanced > Export Telegram data) "
            "and HTML format (messages.html from per-chat export). "
            "For HTML exports, --chat-id is required."
        ),
    )
    import_parser.add_argument(
        "-p", "--path", required=True, help="Path to export folder (containing result.json or messages.html)"
    )
    import_parser.add_argument(
        "-c",
        "--chat-id",
        type=int,
        help="Chat ID (marked format, e.g. -1001234567890). Required for HTML exports.",
    )
    import_parser.add_argument(
        "--dry-run", action="store_true", help="Parse and validate without writing to DB or copying media"
    )
    import_parser.add_argument(
        "--skip-media", action="store_true", help="Import only messages/metadata, skip media files"
    )
    import_parser.add_argument(
        "--merge", action="store_true", help="Allow importing into a chat that already has messages"
    )

    # Fill gaps command
    fill_gaps_parser = subparsers.add_parser(
        "fill-gaps",
        help="Detect and fill message gaps from failed backups",
        description=(
            "Scans backed-up chats for gaps in message ID sequences "
            "and recovers skipped messages from Telegram. "
            "Gaps are caused by API errors, rate limits, or interruptions "
            "during previous backup runs."
        ),
    )
    fill_gaps_parser.add_argument(
        "-c", "--chat-id", type=int, help="Fill gaps only for this specific chat ID"
    )
    fill_gaps_parser.add_argument(
        "-t", "--threshold", type=int, default=None,
        help="Minimum gap size to investigate (overrides GAP_THRESHOLD env var)",
    )
    fill_gaps_parser.add_argument(
        "--force", action="store_true",
        help="Re-check gaps an earlier run already found empty (deleted messages)",
    )

    # Backfill details command (explicit only: never run by a backup or the scheduler)
    details_parser = subparsers.add_parser(
        "backfill-details",
        help="Fill from Telegram the edit flags older releases did not keep",
        description=(
            "Messages archived before the edit_hide flag was kept show a pencil "
            "when only a reaction moved their edit time. This asks Telegram for "
            "those messages again, in batches of 100, and fills only the missing "
            "flag, for the edit time the archive holds: text, dates, versions "
            "and every other stored field stay as they are. A message whose edit "
            "time moved since is left for the next sync, which records it as an "
            "edit. Messages Telegram no longer serves are counted and skipped. "
            "Run it again to resume; a second run fills nothing new. It is a dry "
            "run unless given --apply."
        ),
    )
    details_parser.add_argument("-c", "--chat-id", type=int, help="Only this chat (default: every chat)")
    details_parser.add_argument("--apply", action="store_true", help="Write the changes (default: dry run)")

    # Backfill payloads command (explicit only: never run by a backup or the scheduler)
    payloads_parser = subparsers.add_parser(
        "backfill-payloads",
        help="Fill old locations, venues, live locations and contacts from Telegram, with map pictures",
        description=(
            "Messages archived before locations and contacts were kept have a "
            "media row and no payload, so the viewer cannot draw their card. "
            "This asks Telegram for those messages again, in batches of 100, and "
            "adds only the missing payload: text, dates, reactions and every "
            "other stored field stay as they are. On the same reads it fetches "
            "the map picture Telegram draws for a location (from Telegram "
            "itself, at most 500 per run), and clears the leftover vCard path of "
            "a contact once its content is kept; files on disk are not touched. "
            "Messages Telegram no longer serves are counted and skipped. Run it "
            "again to resume; a second run adds nothing new. It is a dry run "
            "unless given --apply."
        ),
    )
    payloads_parser.add_argument("-c", "--chat-id", type=int, help="Only this chat (default: every chat)")
    payloads_parser.add_argument("--apply", action="store_true", help="Write the changes (default: dry run)")

    return parser


async def run_export(args) -> int:
    """Run export command."""
    from .config import Config, setup_logging
    from .export_backup import BackupExporter

    try:
        config = Config()
        setup_logging(config)

        exporter = await BackupExporter.create(config)
        try:
            await exporter.export_to_json(
                args.output, args.chat_id, args.start_date, args.end_date, getattr(args, "changed_since", None)
            )
        finally:
            await exporter.close()
        return 0
    except Exception as e:
        print(f"Export failed: {e}", file=sys.stderr)
        return 1


async def run_stats(args) -> int:
    """Run stats command."""
    from .config import Config, setup_logging
    from .export_backup import BackupExporter

    try:
        config = Config()
        setup_logging(config)

        exporter = await BackupExporter.create(config)
        try:
            await exporter.show_statistics()
        finally:
            await exporter.close()
        return 0
    except Exception as e:
        print(f"Stats failed: {e}", file=sys.stderr)
        return 1


async def run_status(args) -> int:
    """Run status command: 0 when the archive is healthy, 1 when it is not or cannot be read."""
    import json

    from .config import Config, setup_logging
    from .db import close_adapter, create_adapter
    from .status import collect_status, effective_schedule, format_status, health_problems

    try:
        config = Config()
        setup_logging(config)

        db = await create_adapter()
        try:
            status = await collect_status(db)
            schedule = await effective_schedule(db, config.schedule)
        finally:
            await close_adapter()
        problems = health_problems(status, schedule, listener_expected=config.enable_listener)
    except Exception as e:
        print(f"Status failed: {e}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps({**status, "schedule": schedule, "healthy": not problems, "problems": problems}, indent=2))
    else:
        print(format_status(status, problems))
    return 1 if problems else 0


async def run_check_media(args) -> int:
    """Run check-media: 1 when a dry run finds a file missing or a repair fails."""
    from .config import Config, setup_logging
    from .db import close_adapter, create_adapter
    from .media_integrity import check_media, format_media_check

    try:
        config = Config()
        setup_logging(config)
        db = await create_adapter()
        try:
            report = await check_media(db, config.media_path, repair=args.repair, chat_id=args.chat_id)
        finally:
            await close_adapter()
    except RuntimeError as e:
        # check_media's own refusal (the media folder is not visible): no path in it.
        print(f"Media check failed: {e}. Nothing was changed", file=sys.stderr)
        return 1
    except Exception as e:
        # The type only: a driver or filesystem error can quote a path.
        print(f"Media check failed: {type(e).__name__}", file=sys.stderr)
        return 1
    for line in format_media_check(report, repair=args.repair):
        print(line)
    if args.repair:
        return 1 if report["restore_failed"] or report["refetch_failed"] else 0
    return 1 if report["broken_links"] or report["missing_files"] else 0


async def run_list_chats(args) -> int:
    """Run list-chats command."""
    from .config import Config, setup_logging
    from .export_backup import BackupExporter

    try:
        config = Config()
        setup_logging(config)

        exporter = await BackupExporter.create(config)
        try:
            await exporter.list_chats()
        finally:
            await exporter.close()
        return 0
    except Exception as e:
        print(f"List chats failed: {e}", file=sys.stderr)
        return 1


async def run_import(args) -> int:
    """Run import command."""
    from .config import Config, setup_logging
    from .telegram_import import TelegramImporter

    try:
        config = Config()
        setup_logging(config)

        importer = await TelegramImporter.create(config.media_path)
        try:
            summary = await importer.run(
                export_path=args.path,
                chat_id_override=args.chat_id,
                dry_run=args.dry_run,
                skip_media=args.skip_media,
                merge=args.merge,
            )
            prefix = "[DRY RUN] " if args.dry_run else ""
            print(f"\n{prefix}Import complete:")
            print(f"  Chats: {summary['chats_imported']}")
            print(f"  Messages: {summary['total_messages']}")
            print(f"  Media files: {summary['total_media']}")
            for detail in summary["details"]:
                print(
                    f"  - {detail['chat_name']} (ID {detail['chat_id']}): "
                    f"{detail['messages']} messages, {detail['media']} media"
                )
        finally:
            await importer.close()
        return 0
    except Exception as e:
        print(f"Import failed: {e}", file=sys.stderr)
        return 1


async def run_fill_gaps_cmd(args) -> int:
    """Run fill-gaps command."""
    from .config import Config, setup_logging
    from .telegram_backup import run_fill_gaps

    try:
        config = Config()
        if args.threshold is not None:
            config.gap_threshold = args.threshold
        setup_logging(config)

        summary = await run_fill_gaps(config, chat_id=args.chat_id, force=args.force)
        print("\nGap-fill complete:")
        print(f"  Chats scanned: {summary['chats_scanned']}")
        print(f"  Chats with gaps: {summary['chats_with_gaps']}")
        print(f"  Total gaps found: {summary['total_gaps']}")
        print(f"  Gaps skipped (already found empty): {summary.get('known_empty_skipped', 0)}")
        print(f"  Messages recovered: {summary['total_recovered']}")
        if summary["details"]:
            for detail in summary["details"]:
                print(
                    f"  - {detail['chat_name']} (ID {detail['chat_id']}): "
                    f"{detail['gaps']} gaps, {detail['recovered']} recovered"
                )
        return 0
    except Exception as e:
        print(f"Gap-fill failed: {e}", file=sys.stderr)
        return 1


async def run_backfill_details_cmd(args) -> int:
    """Re-read old edited messages and fill the edit flag older releases did not keep."""
    from .config import Config, setup_logging
    from .telegram_backup import run_backfill_details

    try:
        config = Config()
        setup_logging(config)
        summary = await run_backfill_details(config, chat_id=args.chat_id, apply=args.apply)
    except Exception as e:
        # The type only: Telethon error text can carry a peer or a phone.
        print(f"Details backfill failed: {type(e).__name__}", file=sys.stderr)
        return 1
    prefix = "" if args.apply else "[DRY RUN] "
    edits = summary["edits"]
    print(f"\n{prefix}Details backfill complete:")
    print(f"  Edit flags filled, hidden:       {edits['hidden']}")
    print(f"  Edit flags filled, shown:        {edits['shown']}")
    print(f"  Edits with a later edit time:    {edits['date_changed']}")
    print(f"  Edit flags filled meanwhile:     {edits['already_filled']}")
    print(f"  Edits not served:                {edits['not_served']}")
    print(f"  Chats scanned:                   {summary['chats_scanned']}")
    print(f"  Chats Telegram no longer serves: {summary['chats_unavailable']}")
    print(f"  Errors:                          {summary['errors']}")
    if summary["flood_wait_seconds"]:
        print(f"  Stopped by a FloodWait of {summary['flood_wait_seconds']}s; run again later")
        return 1
    return 1 if summary["errors"] else 0


async def run_backfill_payloads_cmd(args) -> int:
    """Re-read old location, venue, live location and contact messages and add their payload and map picture."""
    from .config import Config, setup_logging
    from .telegram_backup import run_backfill_payloads

    try:
        config = Config()
        setup_logging(config)
        summary = await run_backfill_payloads(config, chat_id=args.chat_id, apply=args.apply)
    except Exception as e:
        # The type only: Telethon error text can carry a peer or a phone.
        print(f"Payload backfill failed: {type(e).__name__}", file=sys.stderr)
        return 1
    prefix = "" if args.apply else "[DRY RUN] "
    print(f"\n{prefix}Payload backfill complete:")
    print(f"  {'Kind':<10}{'Filled':>8}{'Already there':>15}{'Not served':>12}")
    for kind, counts in sorted(summary["kinds"].items()):
        print(f"  {kind:<10}{counts['filled']:>8}{counts['already_present']:>15}{counts['not_served']:>12}")
    maps = summary["maps"]
    print(f"  Chats scanned:                   {summary['chats_scanned']}")
    print(f"  Chats Telegram no longer serves: {summary['chats_unavailable']}")
    print(f"  Leftover paths cleared:          {summary['paths_cleared']}")
    print(f"  Leftover paths kept:             {summary['paths_kept']}")
    print(f"  Contacts read from vCard files:  {summary['vcards_recovered']}")
    print(f"  Map pictures saved:              {maps['saved']}")
    print(f"  Map pictures not served:         {maps['not_served']}")
    print(f"  Map pictures with no point:      {maps['no_point']}")
    print(f"  Map pictures deferred:           {maps['deferred']}")
    print(f"  Map picture errors:              {maps['errors']}")
    print(f"  Errors:                          {summary['errors']}")
    if not args.apply:
        print("Nothing was written. Run again with --apply to write these changes.")
    if summary["flood_wait_seconds"]:
        print(f"  Stopped by a FloodWait of {summary['flood_wait_seconds']}s; run again later")
        return 1
    return 1 if summary["errors"] or maps["errors"] else 0


def run_auth(args) -> int:
    """Run authentication setup."""
    from .setup_auth import main as auth_main

    return auth_main(qr=getattr(args, "qr", False))


def run_backup(args) -> int:
    """Run one-time backup."""
    from .telegram_backup import main as backup_main

    return backup_main()


def run_schedule(args) -> int:
    """Run scheduled backups."""
    from .scheduler import main as scheduler_main

    return asyncio.run(scheduler_main())


def main() -> int:
    """Main entry point."""
    parser = create_parser()

    # If no arguments, show help
    if len(sys.argv) == 1:
        parser.print_help()
        return 0

    args = parser.parse_args()

    # Handle --data-dir option
    if args.data_dir:
        data_path = Path(args.data_dir).resolve()
        backup_path = data_path / "backups"
        session_path = data_path / "session"

        # Set environment variables that Config will read
        os.environ["BACKUP_PATH"] = str(backup_path)
        os.environ["SESSION_DIR"] = str(session_path)

        # Create directories if they don't exist
        backup_path.mkdir(parents=True, exist_ok=True)
        session_path.mkdir(parents=True, exist_ok=True)

    # Dispatch to appropriate command
    if args.command == "auth":
        return run_auth(args)
    elif args.command == "backup":
        return run_backup(args)
    elif args.command == "schedule":
        return run_schedule(args)
    elif args.command == "export":
        return asyncio.run(run_export(args))
    elif args.command == "export-chat":
        from .export_backup import run_export_chat

        return asyncio.run(run_export_chat(args))
    elif args.command == "stats":
        return asyncio.run(run_stats(args))
    elif args.command == "status":
        return asyncio.run(run_status(args))
    elif args.command == "check-media":
        return asyncio.run(run_check_media(args))
    elif args.command == "list-chats":
        return asyncio.run(run_list_chats(args))
    elif args.command == "import":
        return asyncio.run(run_import(args))
    elif args.command == "fill-gaps":
        return asyncio.run(run_fill_gaps_cmd(args))
    elif args.command == "backfill-details":
        return asyncio.run(run_backfill_details_cmd(args))
    elif args.command == "backfill-payloads":
        return asyncio.run(run_backfill_payloads_cmd(args))
    else:
        parser.print_help()
        return 0


if __name__ == "__main__":
    sys.exit(main())
