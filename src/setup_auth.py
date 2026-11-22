"""
Interactive authentication setup for Telegram.
Run this script once to authenticate and save the session file.
"""

import asyncio
import getpass
import logging
import os
import re
import sqlite3
import sys
from datetime import UTC, datetime

from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError
from telethon.tl import functions, types

# Each QR login token lives about 30 seconds, so this waits about 5 minutes
# for the scan before giving up.
QR_LOGIN_MAX_TOKENS = 10

# Seconds to keep waiting past a token's expiry. A scan confirmed in the
# token's last moment still reaches wait(), which then handles the success,
# DC migration and 2FA replies itself. It also keeps a local clock that runs
# ahead from timing out at once and burning every token.
QR_LOGIN_GRACE_SECONDS = 5


class QRLoginExpiredError(Exception):
    """Every QR token expired without a scan: an expected outcome, not a crash."""


def _print_permission_error_help():
    """Print helpful guidance for permission errors."""
    print("\n" + "=" * 60)
    print("PERMISSION ERROR - Unable to write to session directory")
    print("=" * 60)
    print("\nThis often happens when your user ID doesn't match the")
    print("container's UID (1000). Common solutions:\n")
    print("For Podman users:")
    print("  Add --userns=keep-id:uid=1000,gid=1000 to your run command:")
    print("  podman run --userns=keep-id:uid=1000,gid=1000 -it --rm ...")
    print("\nFor Docker users:")
    print("  Ensure the data directory is owned by UID 1000:")
    print("  mkdir -p data && sudo chown -R 1000:1000 data")
    print("\nAlternatively, run the container with your host UID:")
    print(f"  docker run --user {os.getuid()}:{os.getgid()} ...")
    print("=" * 60)


logger = logging.getLogger(__name__)


def _same_phone_number(left: str | None, right: str | None) -> bool:
    """True when two phone numbers have the same digits, whatever their formatting."""
    left_digits = re.sub(r"\D", "", left or "")
    right_digits = re.sub(r"\D", "", right or "")
    return bool(left_digits) and left_digits == right_digits


def _print_qr(url: str) -> None:
    """Draw ``url`` as a QR code on stdout, then the URL itself.

    ``tty=True`` makes qrcode print fixed white-on-black ANSI colours, so the
    code scans whatever the terminal theme; it raises when stdout is not a
    terminal, hence ``isatty()``.
    """
    import qrcode  # imported here so the code path stays importable without the package

    # A 4-module quiet zone is what the QR spec asks for; phones fail to
    # scan when terminal text sits right against the code.
    qr = qrcode.QRCode(border=4)
    qr.add_data(url)
    qr.make()
    qr.print_ascii(tty=sys.stdout.isatty(), invert=True)
    # The URL is a one-shot login token that expires in about 30 seconds. It
    # is the fallback for terminals that mangle the block characters.
    print(f"\nOr open this link on the phone that is logged in: {url}")


def _print_2fa_header() -> None:
    print("\n" + "=" * 60)
    print("Two-factor authentication is enabled on your account.")
    print("=" * 60)


async def _finish_late_qr_login(client, resp) -> bool:
    """Complete a login that a fresh token request reports; True when done.

    When the previous token was scanned just after wait() gave up, the next
    token request answers with the login itself instead of a new token.
    recreate() stores that reply without looking at it, so this does what
    QRLogin.wait() does with it: import the token on the account's DC when
    Telegram says to migrate, then finish the login. A 2FA account raises
    SessionPasswordNeededError here or in recreate(), and the caller asks for
    the password.
    """
    if isinstance(resp, types.auth.LoginTokenMigrateTo):
        await client._switch_dc(resp.dc_id)
        resp = await client(functions.auth.ImportLoginTokenRequest(resp.token))
    if isinstance(resp, types.auth.LoginTokenSuccess):
        await client._on_login(resp.authorization.user)
        logger.info("Authentication successful!")
        return True
    return False


async def _qr_login(client) -> None:
    """Log the client in by QR scan; returns once Telegram reports the login.

    Raises on failure so the caller's existing exception handling applies.
    Nothing here logs the phone, the user or the token.
    """
    print("\n" + "=" * 60)
    print("Scan this QR code with a Telegram app that is already logged in")
    print("to this account: Settings > Devices > Link Desktop Device.")
    print("The code refreshes by itself when it expires.")
    print("=" * 60)

    qr = await client.qr_login()
    for attempt in range(QR_LOGIN_MAX_TOKENS):
        try:
            # Inside the try: if the previous token was accepted just after
            # the wait gave up, this request is the one that raises
            # SessionPasswordNeededError on a 2FA account.
            if attempt:
                await qr.recreate()
                if await _finish_late_qr_login(client, qr._resp):
                    return
            _print_qr(qr.url)
            left = (qr.expires - datetime.now(UTC)).total_seconds()
            await qr.wait(timeout=max(left, 0) + QR_LOGIN_GRACE_SECONDS)
            logger.info("Authentication successful!")
            return
        except TimeoutError:
            continue
        except SessionPasswordNeededError:
            _print_2fa_header()
            password = getpass.getpass("Enter your 2FA password: ")
            await client.sign_in(password=password)
            logger.info("Authentication successful with 2FA!")
            return
    raise QRLoginExpiredError(
        f"The QR code expired {QR_LOGIN_MAX_TOKENS} times without being scanned. "
        "Run the login again when the phone is ready."
    )


async def _qr_login_or_report(client) -> bool:
    """Run the QR login; on expiry log one plain line and disconnect."""
    try:
        await _qr_login(client)
    except QRLoginExpiredError as e:
        logger.error(str(e))
        await client.disconnect()
        return False
    except BaseException:
        # Any other failure propagates to setup_authentication's handlers;
        # close the connection first so it does not outlive the login.
        await client.disconnect()
        raise
    return True


async def setup_authentication(qr: bool = False):
    """Interactive authentication setup.

    With ``qr`` the login is a QR scan and no code is requested; typing ``qr``
    at the code prompt switches to the same flow.
    """
    try:
        # Load configuration
        from .config import Config, setup_logging

        config = Config()
        config.validate_credentials()
        setup_logging(config)

        logger.info("=" * 60)
        logger.info("Telegram Authentication Setup")
        logger.info("=" * 60)
        logger.info(f"Phone: {config.phone}")
        logger.info(f"Session will be saved to: {config.session_path}")
        logger.info("=" * 60)

        # Create Telegram client
        client = TelegramClient(
            config.session_path,
            config.api_id,
            config.api_hash,
            **config.get_telegram_client_kwargs(),
        )

        # Connect and authenticate
        logger.info("Connecting to Telegram...")
        await client.connect()

        logged_in_by_qr = False
        if not await client.is_user_authorized():
            logger.info("Not authorized yet. Starting authentication process...")

            if qr:
                if not await _qr_login_or_report(client):
                    return False
                logged_in_by_qr = True
            else:
                # Send code request
                await client.send_code_request(config.phone)
                print("\n" + "=" * 60)
                print("A verification code has been sent to your Telegram app.")
                print("Please check your Telegram and enter the code below.")
                print("If no code arrives, type qr to log in with a QR code instead.")
                print("=" * 60)

                # Get code from user
                code = input("Enter verification code (or qr): ").strip()

                if code.lower() == "qr":
                    if not await _qr_login_or_report(client):
                        return False
                    logged_in_by_qr = True
                else:
                    try:
                        # Sign in with code
                        await client.sign_in(config.phone, code)
                        logger.info("Authentication successful!")

                    except Exception as e:
                        # If code is wrong or 2FA is enabled
                        if "Two-steps verification" in str(e) or "password" in str(e).lower():
                            print("\n" + "=" * 60)
                            print("Two-factor authentication is enabled on your account.")
                            print("=" * 60)
                            password = input("Enter your 2FA password: ").strip()
                            await client.sign_in(password=password)
                            logger.info("Authentication successful with 2FA!")
                        else:
                            raise
        else:
            logger.info("Already authorized!")

        # Verify authentication
        me = await client.get_me()
        # A QR scan logs in whichever account scanned it, so a login made in
        # this run is checked against TELEGRAM_PHONE and revoked on a mismatch.
        # (The code path is bound to the phone by Telegram itself.)
        if logged_in_by_qr and not _same_phone_number(me.phone, config.phone):
            await client.log_out()
            logger.error(
                "The account that scanned the QR code does not belong to TELEGRAM_PHONE, so "
                "that login was discarded. Run the login again from the app logged in as "
                "TELEGRAM_PHONE, or correct TELEGRAM_PHONE if the number is written in a "
                "different form."
            )
            return False
        logger.info("=" * 60)
        logger.info("Authentication verified!")
        logger.info(f"Logged in as: {me.first_name} {me.last_name or ''}")
        logger.info(f"Username: @{me.username}" if me.username else "Username: (none)")
        logger.info(f"Phone: {me.phone}")
        logger.info("=" * 60)
        logger.info(f"Session saved to: {config.session_path}")
        logger.info("You can now use this session with Docker or the scheduler.")
        logger.info("=" * 60)

        await client.disconnect()

        return True

    except ValueError as e:
        logger.error(f"Configuration error: {e}")
        logger.error("Please check your .env file and ensure all required variables are set.")
        return False
    except PermissionError as e:
        logger.error(f"Permission denied: {e}")
        _print_permission_error_help()
        return False
    except sqlite3.OperationalError as e:
        if "unable to open database file" in str(e).lower():
            logger.error(f"Database error: {e}")
            _print_permission_error_help()
        else:
            logger.error(f"Database error: {e}", exc_info=True)
        return False
    except Exception as e:
        # Check if it's a permission-related error wrapped in another exception
        error_msg = str(e).lower()
        if "permission denied" in error_msg or "unable to open database file" in error_msg:
            logger.error(f"Authentication failed: {e}")
            _print_permission_error_help()
        else:
            logger.error(f"Authentication failed: {e}", exc_info=True)
        return False


def main(qr: bool = False):
    """Main entry point."""
    print("\n" + "=" * 60)
    print("Telegram Backup - Authentication Setup")
    print("=" * 60)
    print("\nThis script will authenticate your Telegram account and save")
    print("the session file for use with the backup automation.")
    print("\nMake sure you have:")
    print("  1. Created a .env file with your API credentials")
    print("  2. A Telegram app logged in to the account, to receive the code or scan the QR")
    print("\n" + "=" * 60 + "\n")

    # Run authentication
    success = asyncio.run(setup_authentication(qr=qr))

    if success:
        print("\n✓ Setup completed successfully!")
        print("\nNext steps:")
        print("  1. Review your .env configuration")
        print("  2. Run 'python scheduler.py' to start scheduled backups")
        print("  3. Or build and run the Docker container")
        sys.exit(0)
    else:
        print("\n✗ Setup failed. Please check the errors above.")
        sys.exit(1)


if __name__ == "__main__":
    main()
