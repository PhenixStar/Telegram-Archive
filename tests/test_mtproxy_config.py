"""MTProxy support in the Telegram proxy environment configuration."""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from src.config import Config, build_telegram_client_kwargs, build_telegram_proxy_from_env

KEY = "0123456789abcdef0123456789abcdef"
BASE = {
    "TELEGRAM_PROXY_TYPE": "mtproxy",
    "TELEGRAM_PROXY_ADDR": "proxy.example.com",
    "TELEGRAM_PROXY_PORT": "1443",
}


class TestMTProxyConfig(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_mtproxy_uses_randomized_intermediate_connection(self):
        from telethon.network.connection.tcpmtproxy import ConnectionTcpMTProxyRandomizedIntermediate

        env = {
            **BASE,
            "TELEGRAM_PROXY_TYPE": "MTPROXY",
            "TELEGRAM_PROXY_SECRET": "dd" + KEY,
            "CHAT_TYPES": "private",
            "BACKUP_PATH": self.temp_dir,
        }
        with patch.dict(os.environ, env, clear=True):
            config = Config()
            for kwargs in (config.get_telegram_client_kwargs(), build_telegram_client_kwargs()):
                self.assertIs(kwargs["connection"], ConnectionTcpMTProxyRandomizedIntermediate)
                self.assertEqual(kwargs["proxy"], ("proxy.example.com", 1443, "dd" + KEY))
            with self.assertLogs("src.config", level="INFO") as captured:
                config.log_summary()
        output = "\n".join(captured.output)
        self.assertIn("type=mtproxy", output)
        self.assertNotIn(KEY, output)

    def test_socks5_client_kwargs_unchanged(self):
        env = {
            "TELEGRAM_PROXY_TYPE": "socks5",
            "TELEGRAM_PROXY_ADDR": "127.0.0.1",
            "TELEGRAM_PROXY_PORT": "1080",
        }
        with patch.dict(os.environ, env, clear=True):
            kwargs = build_telegram_client_kwargs()
        self.assertNotIn("connection", kwargs)
        self.assertEqual(kwargs["proxy"], {"proxy_type": "socks5", "addr": "127.0.0.1", "port": 1080, "rdns": False})

    def test_unknown_type_rejected(self):
        env = {**BASE, "TELEGRAM_PROXY_TYPE": "http"}
        with patch.dict(os.environ, env, clear=True), self.assertRaises(ValueError) as ctx:
            build_telegram_proxy_from_env()
        self.assertIn("'socks5' or 'mtproxy'", str(ctx.exception))

    def test_secret_required_without_revealing_anything(self):
        with patch.dict(os.environ, BASE, clear=True), self.assertRaises(ValueError) as ctx:
            build_telegram_proxy_from_env()
        self.assertIn("TELEGRAM_PROXY_SECRET is required", str(ctx.exception))

    def test_rejects_socks_credentials_and_true_rdns(self):
        env = {**BASE, "TELEGRAM_PROXY_SECRET": KEY, "TELEGRAM_PROXY_USERNAME": "u", "TELEGRAM_PROXY_PASSWORD": "p"}
        with patch.dict(os.environ, env, clear=True), self.assertRaises(ValueError) as ctx:
            build_telegram_proxy_from_env()
        self.assertIn("invalid for MTProxy", str(ctx.exception))
        env = {**BASE, "TELEGRAM_PROXY_SECRET": KEY, "TELEGRAM_PROXY_RDNS": "true"}
        with patch.dict(os.environ, env, clear=True), self.assertRaises(ValueError) as ctx:
            build_telegram_proxy_from_env()
        self.assertIn("TELEGRAM_PROXY_RDNS must be false", str(ctx.exception))

    def test_false_rdns_is_accepted(self):
        for rdns in ("", "false", "0", "no", "off"):
            env = {**BASE, "TELEGRAM_PROXY_SECRET": KEY, "TELEGRAM_PROXY_RDNS": rdns}
            with self.subTest(rdns=rdns), patch.dict(os.environ, env, clear=True):
                self.assertEqual(build_telegram_proxy_from_env()["proxy_type"], "mtproxy")

    def test_secret_forms_keep_the_full_key(self):
        from telethon.network.connection.tcpmtproxy import TcpMTProxy

        cases = {
            KEY: KEY,
            "dd" + KEY: KEY,
            "DD" + KEY.upper(): KEY,
            # Plain keys whose first byte is dd or ee must not lose it to Telethon's prefix strip.
            "ee23456789abcdef0123456789abcdef": "ee23456789abcdef0123456789abcdef",
            "dd23456789abcdef0123456789abcdef": "dd23456789abcdef0123456789abcdef",
        }
        for raw, key in cases.items():
            with self.subTest(secret=raw), patch.dict(os.environ, {**BASE, "TELEGRAM_PROXY_SECRET": raw}, clear=True):
                self.assertEqual(build_telegram_proxy_from_env()["secret"], key)
                passed = build_telegram_client_kwargs()["proxy"][2]
                self.assertEqual(TcpMTProxy.normalize_secret(passed), bytes.fromhex(key))

    def test_malformed_secret_rejected_without_echo(self):
        cases = {
            "ee" + KEY + "6578616d706c652e636f6d": "FakeTLS (ee) secrets are not supported",
            KEY[:30]: "must be 32 hexadecimal characters",
            KEY + "ab": "must be 32 hexadecimal characters",
            "private-proxy-secret": "must be 32 hexadecimal characters",
        }
        for raw, message in cases.items():
            with self.subTest(secret=raw), patch.dict(os.environ, {**BASE, "TELEGRAM_PROXY_SECRET": raw}, clear=True):
                with self.assertRaises(ValueError) as ctx:
                    build_telegram_proxy_from_env()
                self.assertIn(message, str(ctx.exception))
                self.assertNotIn(raw, str(ctx.exception))

    def test_lone_secret_is_an_incomplete_proxy(self):
        with patch.dict(os.environ, {"TELEGRAM_PROXY_SECRET": KEY}, clear=True), self.assertRaises(ValueError) as ctx:
            build_telegram_proxy_from_env()
        self.assertIn("incomplete", str(ctx.exception))
        self.assertNotIn(KEY, str(ctx.exception))

    def test_socks5_rejects_secret(self):
        env = {
            "TELEGRAM_PROXY_TYPE": "socks5",
            "TELEGRAM_PROXY_ADDR": "proxy.example.com",
            "TELEGRAM_PROXY_PORT": "1080",
            "TELEGRAM_PROXY_SECRET": "private-proxy-secret",
        }
        with patch.dict(os.environ, env, clear=True), self.assertRaises(ValueError) as ctx:
            build_telegram_proxy_from_env()
        self.assertIn("invalid for SOCKS5", str(ctx.exception))
        self.assertNotIn(env["TELEGRAM_PROXY_SECRET"], str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
