"""QR-code login path of the interactive auth setup."""

import os
import shutil
import tempfile
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telethon.errors import SessionPasswordNeededError
from telethon.tl import types

from src import setup_auth
from src.setup_auth import QR_LOGIN_MAX_TOKENS, _same_phone_number, setup_authentication


def _qr_login_obj(wait_side_effect=None):
    qr = MagicMock()
    qr.url = "tg://login?token=abc"
    qr.expires = datetime.now(UTC) + timedelta(seconds=30)
    qr.wait = AsyncMock(side_effect=wait_side_effect)
    qr.recreate = AsyncMock()
    qr._resp = MagicMock()  # a fresh token, not a login reply
    return qr


def _client(qr, phone="+1234567890"):
    client = AsyncMock()
    client.is_user_authorized = AsyncMock(return_value=False)
    client.qr_login = AsyncMock(return_value=qr)
    client.get_me = AsyncMock(
        return_value=MagicMock(first_name="J", last_name=None, username=None, phone=phone.lstrip("+"))
    )
    return client


def _env(temp_dir):
    return {
        "TELEGRAM_API_ID": "12345",
        "TELEGRAM_API_HASH": "abcdef",
        "TELEGRAM_PHONE": "+1234567890",
        "CHAT_TYPES": "private",
        "BACKUP_PATH": temp_dir,
    }


@pytest.fixture
def temp_dir():
    d = tempfile.mkdtemp()
    yield d
    shutil.rmtree(d, ignore_errors=True)


def test_same_phone_number_ignores_formatting():
    assert _same_phone_number("+1 (234) 567-890", "1234567890")
    assert not _same_phone_number("1234567890", "1234567891")
    assert not _same_phone_number(None, "1234567890")


@pytest.mark.asyncio
async def test_qr_flag_logs_in_without_requesting_a_code(temp_dir):
    client = _client(_qr_login_obj())
    with (
        patch.dict(os.environ, _env(temp_dir), clear=True),
        patch("src.setup_auth.TelegramClient", return_value=client),
        patch("src.setup_auth._print_qr") as printed,
        patch("builtins.print"),
    ):
        assert await setup_authentication(qr=True) is True
    client.send_code_request.assert_not_awaited()
    printed.assert_called_once_with("tg://login?token=abc")


@pytest.mark.asyncio
async def test_typing_qr_at_the_code_prompt_switches_to_qr(temp_dir):
    client = _client(_qr_login_obj())
    with (
        patch.dict(os.environ, _env(temp_dir), clear=True),
        patch("src.setup_auth.TelegramClient", return_value=client),
        patch("src.setup_auth._print_qr"),
        patch("builtins.input", return_value="QR"),
        patch("builtins.print"),
    ):
        assert await setup_authentication() is True
    client.send_code_request.assert_awaited_once()
    client.sign_in.assert_not_awaited()
    client.qr_login.assert_awaited_once()


@pytest.mark.asyncio
async def test_qr_2fa_password_is_read_without_echo(temp_dir):
    qr = _qr_login_obj(wait_side_effect=SessionPasswordNeededError(request=None))
    client = _client(qr)
    with (
        patch.dict(os.environ, _env(temp_dir), clear=True),
        patch("src.setup_auth.TelegramClient", return_value=client),
        patch("src.setup_auth._print_qr"),
        patch("src.setup_auth.getpass.getpass", return_value="hunter2") as ask,
        patch("builtins.print"),
    ):
        assert await setup_authentication(qr=True) is True
    ask.assert_called_once()
    client.sign_in.assert_awaited_once_with(password="hunter2")


@pytest.mark.asyncio
async def test_qr_expiring_every_time_fails_and_disconnects(temp_dir):
    qr = _qr_login_obj(wait_side_effect=TimeoutError())
    client = _client(qr)
    with (
        patch.dict(os.environ, _env(temp_dir), clear=True),
        patch("src.setup_auth.TelegramClient", return_value=client),
        patch("src.setup_auth._print_qr"),
        patch("builtins.print"),
    ):
        assert await setup_authentication(qr=True) is False
    assert qr.wait.await_count == QR_LOGIN_MAX_TOKENS
    assert qr.recreate.await_count == QR_LOGIN_MAX_TOKENS - 1
    client.disconnect.assert_awaited()


@pytest.mark.asyncio
async def test_qr_login_by_wrong_account_is_logged_out(temp_dir):
    client = _client(_qr_login_obj(), phone="+9999999999")
    with (
        patch.dict(os.environ, _env(temp_dir), clear=True),
        patch("src.setup_auth.TelegramClient", return_value=client),
        patch("src.setup_auth._print_qr"),
        patch("builtins.print"),
    ):
        assert await setup_authentication(qr=True) is False
    client.log_out.assert_awaited_once()


@pytest.mark.asyncio
async def test_qr_flag_is_ignored_when_already_authorized(temp_dir):
    client = _client(_qr_login_obj())
    client.is_user_authorized = AsyncMock(return_value=True)
    with (
        patch.dict(os.environ, _env(temp_dir), clear=True),
        patch("src.setup_auth.TelegramClient", return_value=client),
        patch("builtins.print"),
    ):
        assert await setup_authentication(qr=True) is True
    client.qr_login.assert_not_awaited()
    client.log_out.assert_not_awaited()


@pytest.mark.asyncio
async def test_late_scan_login_success_finishes_the_login():
    client = AsyncMock()
    user = MagicMock()
    resp = MagicMock(spec=types.auth.LoginTokenSuccess, authorization=MagicMock(user=user))
    assert await setup_auth._finish_late_qr_login(client, resp) is True
    client._on_login.assert_awaited_once_with(user)


@pytest.mark.asyncio
async def test_late_scan_with_a_plain_token_is_not_a_login():
    assert await setup_auth._finish_late_qr_login(AsyncMock(), MagicMock()) is False


def test_print_qr_draws_code_and_link(capsys):
    setup_auth._print_qr("tg://login?token=abc")
    out = capsys.readouterr().out
    assert "tg://login?token=abc" in out
    assert len(out.splitlines()) > 10
