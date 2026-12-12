"""Unit tests for telegram_bot.py."""

from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import telegram_bot


class _MockTelegramState:
    def __init__(self) -> None:
        self.sent_messages: list[dict] = []
        self.updates_batches: list[list[dict]] = []
        self.calls: int = 0


class _MockTelegramHandler(BaseHTTPRequestHandler):
    state: _MockTelegramState

    def log_message(self, format: str, *args) -> None:  # noqa: A002, ARG002
        return

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        payload = json.loads(raw)

        if self.path.endswith("/sendMessage"):
            self.state.sent_messages.append(payload)
            body = json.dumps({"ok": True, "result": {"message_id": 1}}).encode("utf-8")
        elif self.path.endswith("/getUpdates"):
            idx = self.state.calls
            self.state.calls += 1
            batch = self.state.updates_batches[idx] if idx < len(self.state.updates_batches) else []
            body = json.dumps({"ok": True, "result": batch}).encode("utf-8")
        else:
            body = json.dumps({"ok": False, "description": "unknown"}).encode("utf-8")

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _start_mock_telegram(state: _MockTelegramState) -> tuple[ThreadingHTTPServer, str]:
    handler_cls = type("BoundTelegramHandler", (_MockTelegramHandler,), {"state": state})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


class TestTelegramBot(unittest.TestCase):
    def test_extract_otp_code(self) -> None:
        self.assertEqual(telegram_bot.extract_otp_code("482910"), "482910")
        self.assertEqual(telegram_bot.extract_otp_code("OTP is 1234."), "1234")
        self.assertIsNone(telegram_bot.extract_otp_code("hello there"))
        self.assertIsNone(telegram_bot.extract_otp_code("123"))

    def test_poll_ignores_wrong_chat_and_invalid_text_then_accepts_otp(self) -> None:
        state = _MockTelegramState()
        state.updates_batches = [
            [{"update_id": 10, "message": {"chat": {"id": 99999}, "text": "111111"}}],
            [{"update_id": 11, "message": {"chat": {"id": 12345}, "text": "not a code"}}],
            [{"update_id": 12, "message": {"chat": {"id": 12345}, "text": "Use 654321"}}],
        ]
        server, base_url = _start_mock_telegram(state)
        try:
            otp = telegram_bot.poll_for_telegram_otp(
                "TEST_TOKEN",
                "12345",
                timeout_seconds=10,
                initial_offset=10,
                poll_interval_seconds=1,
                api_base=base_url,
            )
            self.assertEqual(otp, "654321")
            self.assertEqual(len(state.sent_messages), 1)
            self.assertIn("4-8 digit OTP", state.sent_messages[0]["text"])
        finally:
            server.shutdown()
            server.server_close()

    def test_discover_chat_id_and_send_message(self) -> None:
        state = _MockTelegramState()
        state.updates_batches = [
            [],
            [{"update_id": 50, "message": {"chat": {"id": 777888, "username": "nilesh"}, "text": "/start"}}],
        ]
        server, base_url = _start_mock_telegram(state)
        try:
            found = telegram_bot.discover_chat_id("TEST_TOKEN", wait_seconds=5, api_base=base_url)
            self.assertEqual(found, ("777888", "nilesh"))
            ok = telegram_bot.send_telegram_message("TEST_TOKEN", "777888", "Connected!", api_base=base_url)
            self.assertTrue(ok)
            self.assertEqual(state.sent_messages[0]["chat_id"], "777888")
        finally:
            server.shutdown()
            server.server_close()

    def test_send_telegram_message_handles_missing_creds(self) -> None:
        with mock.patch("telegram_bot.telegram_api_call") as mock_api:
            self.assertFalse(telegram_bot.send_telegram_message("", "123", "hi"))
            mock_api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
