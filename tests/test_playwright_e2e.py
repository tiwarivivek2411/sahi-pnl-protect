"""Real Playwright + headless Chrome end-to-end tests against a local mock Sahi server."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import sahi_pnl_protect as spp
from tests.test_telegram_bot import _MockTelegramState, _start_mock_telegram


class MockSahiState:
    def __init__(self, *, require_otp: bool = False, api_account_value: float | None = 250000.0) -> None:
        self.require_otp = require_otp
        self.api_account_value = api_account_value
        self.logged_in = False
        self.submitted_phone: str | None = None
        self.submitted_pin: str | None = None
        self.saved_pnl: dict | None = None


class MockSahiHandler(BaseHTTPRequestHandler):
    state: MockSahiState

    def log_message(self, format: str, *args) -> None:  # noqa: A002, ARG002
        return

    def _send_html(self, html: str, status: int = 200) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/":
            if self.state.require_otp:
                self._send_html(
                    """
                    <html><body>
                      <div id="otp-view">
                        <h1>Verify OTP</h1>
                        <input name="otp" placeholder="Enter OTP" />
                        <button type="submit" id="otp-btn">Verify</button>
                      </div>
                      <div id="app-view" style="display:none;">
                        <nav><a href="#funds" id="nav-funds">Funds</a><a href="#positions" id="nav-positions">Positions</a></nav>
                        <section id="positions-section" style="display:none;">
                          <button id="open-pnl">Set P&amp;L Protect</button>
                          <div id="pnl-modal" style="display:none;">
                            <input name="pnl_stop" placeholder="P&L Stop" />
                            <button id="save-pnl">Save</button>
                          </div>
                        </section>
                      </div>
                      <script>
                        document.getElementById('otp-btn').addEventListener('click', async () => {
                          const otp = document.querySelector("input[name='otp']").value;
                          if (otp === '654321') {
                            await fetch('/sahi/api/funds');
                            document.getElementById('otp-view').style.display = 'none';
                            document.getElementById('app-view').style.display = 'block';
                          }
                        });
                        document.getElementById('nav-positions').addEventListener('click', (e) => {
                          e.preventDefault();
                          document.getElementById('positions-section').style.display = 'block';
                        });
                        document.getElementById('open-pnl').addEventListener('click', () => {
                          document.getElementById('pnl-modal').style.display = 'block';
                        });
                        document.getElementById('save-pnl').addEventListener('click', async () => {
                          const stop = document.querySelector("input[name='pnl_stop']").value;
                          await fetch('/sahi/api/pnl-protect', {
                            method: 'POST',
                            headers: {'Content-Type': 'application/json'},
                            body: JSON.stringify({stop})
                          });
                        });
                      </script>
                    </body></html>
                    """
                )
                return
            self._send_html(
                """
                <html><body>
                  <div id="login-view">
                    <h2>Enter PIN</h2>
                    <input type="password" name="pin" placeholder="Enter PIN" />
                    <button type="submit" id="login-btn">Login</button>
                  </div>
                  <div id="app-view" style="display:none;">
                    <nav>
                      <a href="#funds" id="nav-funds">Funds</a>
                      <a href="#positions" id="nav-positions">Positions</a>
                    </nav>
                    <section id="funds-section" style="display:none;">
                      <div>Account Value (T-1)</div>
                      <div data-testid="account-value">₹ 2,50,000.00</div>
                    </section>
                    <section id="positions-section" style="display:none;">
                      <button id="open-pnl">Set P&amp;L Protect</button>
                      <div id="disclaimer-modal" style="display:none;">
                        <input type="checkbox" id="disc-cb" />
                        <button id="disc-agree">Agree</button>
                      </div>
                      <div id="pnl-modal" style="display:none;">
                        <input name="pnl_stop" placeholder="P&L Stop" />
                        <input name="profit_target" placeholder="Profit Target" />
                        <input type="checkbox" name="kill_switch" />
                        <button id="save-pnl">Save</button>
                      </div>
                    </section>
                  </div>
                  <script>
                    document.getElementById('login-btn').addEventListener('click', async () => {
                      const pin = document.querySelector("input[name='pin']").value;
                      await fetch('/sahi/api/login', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({pin})
                      });
                      document.getElementById('login-view').style.display = 'none';
                      document.getElementById('app-view').style.display = 'block';
                    });
                    document.getElementById('nav-funds').addEventListener('click', async (e) => {
                      e.preventDefault();
                      await fetch('/sahi/api/funds');
                      document.getElementById('funds-section').style.display = 'block';
                      document.getElementById('positions-section').style.display = 'none';
                    });
                    document.getElementById('nav-positions').addEventListener('click', (e) => {
                      e.preventDefault();
                      document.getElementById('funds-section').style.display = 'none';
                      document.getElementById('positions-section').style.display = 'block';
                    });
                    document.getElementById('open-pnl').addEventListener('click', () => {
                      document.getElementById('disclaimer-modal').style.display = 'block';
                    });
                    document.getElementById('disc-agree').addEventListener('click', () => {
                      document.getElementById('disclaimer-modal').style.display = 'none';
                      document.getElementById('pnl-modal').style.display = 'block';
                    });
                    document.getElementById('save-pnl').addEventListener('click', async () => {
                      const stop = document.querySelector("input[name='pnl_stop']").value;
                      const target = document.querySelector("input[name='profit_target']").value;
                      const kill = document.querySelector("input[name='kill_switch']").checked;
                      await fetch('/sahi/api/pnl-protect', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({stop, target, kill})
                      });
                    });
                  </script>
                </body></html>
                """
            )
            return

        if self.path == "/spa":
            self._send_html(
                """
                <html><body>
                  <div id="login-view">
                    <input type="tel" name="phone" placeholder="Mobile" />
                    <input type="password" name="pin" placeholder="Enter PIN" />
                    <button type="submit" id="login-btn">Login</button>
                  </div>
                  <div id="app-view" style="display:none;">
                    <nav>
                      <a href="#funds" id="nav-funds">Funds</a>
                      <a href="#positions" id="nav-positions">Positions</a>
                    </nav>
                    <section id="positions-section" style="display:none;">
                      <button id="open-pnl">Set P&amp;L Protect</button>
                      <div role="dialog" id="pnl-dialog" style="display:none;">
                        <input name="pnl_stop" placeholder="P&L Stop" />
                        <input type="checkbox" name="kill_switch" checked />
                        <button id="confirm-pnl">Confirm</button>
                      </div>
                    </section>
                  </div>
                  <script>
                    fetch('/sahi/api/profile');
                    document.getElementById('login-btn').addEventListener('click', async () => {
                      const phone = document.querySelector("input[name='phone']").value;
                      const pin = document.querySelector("input[name='pin']").value;
                      await fetch('/sahi/api/login', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({phone, pin})
                      });
                      setTimeout(() => {
                        document.getElementById('login-view').style.display = 'none';
                        document.getElementById('app-view').style.display = 'block';
                      }, 4700);
                    });
                    document.getElementById('nav-funds').addEventListener('click', async (e) => {
                      e.preventDefault();
                      await fetch('/sahi/api/funds');
                    });
                    document.getElementById('nav-positions').addEventListener('click', (e) => {
                      e.preventDefault();
                      document.getElementById('positions-section').style.display = 'block';
                    });
                    document.getElementById('open-pnl').addEventListener('click', () => {
                      setTimeout(() => {
                        document.getElementById('pnl-dialog').style.display = 'block';
                      }, 2000);
                    });
                    document.getElementById('confirm-pnl').addEventListener('click', async () => {
                      const stop = document.querySelector("input[name='pnl_stop']").value;
                      const kill = document.querySelector("input[name='kill_switch']").checked;
                      await fetch('/sahi/api/pnl-protect', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({stop, kill})
                      });
                    });
                  </script>
                </body></html>
                """
            )
            return

        if self.path == "/sahi/api/profile":
            self._send_json({"available_cash": 1000})
            return

        if self.path == "/sahi/api/funds":
            if self.state.api_account_value is not None:
                self._send_json({"account_value": self.state.api_account_value})
            else:
                self._send_json({"status": "ok"})
            return

        self._send_json({"error": "not found"}, status=404)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        data = json.loads(raw)

        if self.path == "/sahi/api/login":
            self.state.submitted_phone = data.get("phone")
            self.state.submitted_pin = data.get("pin")
            self.state.logged_in = True
            self._send_json({"ok": True})
            return

        if self.path == "/sahi/api/pnl-protect":
            self.state.saved_pnl = data
            self._send_json({"ok": True})
            return

        self._send_json({"error": "not found"}, status=404)


def _start_server(state: MockSahiState) -> tuple[ThreadingHTTPServer, str]:
    handler_cls = type("BoundHandler", (MockSahiHandler,), {"state": state})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


class TestPlaywrightEndToEnd(unittest.TestCase):
    def test_e2e_pin_login_api_account_value_and_save_pnl_protect(self) -> None:
        state = MockSahiState(require_otp=False, api_account_value=250000.0)
        server, base_url = _start_server(state)
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp = Path(tmpdir)
                cfg = spp.load_config(spp.EXAMPLE_CONFIG_PATH)
                cfg["url"] = base_url
                cfg["headless"] = True
                cfg["profit_target_percent"] = 2.0
                cfg["enable_kill_switch"] = True

                args = spp.parse_args(["--force"])
                with mock.patch.object(spp, "PROFILE_DIR", tmp / "profile"), mock.patch.object(
                    spp, "LOG_DIR", tmp / "logs"
                ), mock.patch.object(spp, "notify_macos"), mock.patch.dict(
                    os.environ, {"SAHI_PIN": "4321"}, clear=False
                ):
                    exit_code = spp.run_automation(args, cfg)

                self.assertEqual(exit_code, spp.EXIT_OK)
                self.assertEqual(state.submitted_pin, "4321")
                self.assertEqual(
                    state.saved_pnl,
                    {"stop": "-2500", "target": "5000", "kill": True},
                )
                self.assertTrue((tmp / "logs" / "pnl_protect_filled.png").exists())
                self.assertTrue((tmp / "logs" / "pnl_protect_saved.png").exists())
        finally:
            server.shutdown()
            server.server_close()

    def test_e2e_dom_fallback_dry_run_and_inspect(self) -> None:
        state = MockSahiState(require_otp=False, api_account_value=None)
        server, base_url = _start_server(state)
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp = Path(tmpdir)
                cfg = spp.load_config(spp.EXAMPLE_CONFIG_PATH)
                cfg["url"] = base_url
                cfg["headless"] = True

                with mock.patch.object(spp, "PROFILE_DIR", tmp / "profile"), mock.patch.object(
                    spp, "LOG_DIR", tmp / "logs"
                ), mock.patch.object(spp, "notify_macos"), mock.patch.dict(
                    os.environ, {"SAHI_PIN": "9876"}, clear=False
                ):
                    dry_code = spp.run_automation(spp.parse_args(["--force", "--dry-run"]), cfg)
                    self.assertEqual(dry_code, spp.EXIT_OK)
                    self.assertIsNone(state.saved_pnl)
                    self.assertTrue((tmp / "logs" / "pnl_protect_filled.png").exists())
                    self.assertFalse((tmp / "logs" / "pnl_protect_saved.png").exists())

                    inspect_code = spp.run_automation(spp.parse_args(["--force", "--inspect"]), cfg)
                    self.assertEqual(inspect_code, spp.EXIT_OK)
                    dump_path = tmp / "logs" / "inspect_dump.json"
                    self.assertTrue(dump_path.exists())
                    dump = json.loads(dump_path.read_text(encoding="utf-8"))
                    self.assertGreater(len(dump["elements"]), 0)
        finally:
            server.shutdown()
            server.server_close()

    def test_e2e_otp_returns_exit_otp_required(self) -> None:
        state = MockSahiState(require_otp=True)
        server, base_url = _start_server(state)
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp = Path(tmpdir)
                cfg = spp.load_config(spp.EXAMPLE_CONFIG_PATH)
                cfg["url"] = base_url
                cfg["headless"] = True

                with mock.patch.object(spp, "PROFILE_DIR", tmp / "profile"), mock.patch.object(
                    spp, "LOG_DIR", tmp / "logs"
                ), mock.patch.object(spp, "notify_macos"), mock.patch.object(
                    spp, "get_telegram_credentials", return_value=(None, None)
                ), mock.patch.dict(
                    os.environ, {"SAHI_PIN": "4321"}, clear=False
                ):
                    code = spp.run_automation(spp.parse_args(["--force"]), cfg)
                    self.assertEqual(code, spp.EXIT_OTP_REQUIRED)
                    self.assertTrue((tmp / "logs" / "login_failed.png").exists())
        finally:
            server.shutdown()
            server.server_close()

    def test_e2e_telegram_otp_login_and_save_pnl_protect(self) -> None:
        state = MockSahiState(require_otp=True, api_account_value=300000.0)
        server, base_url = _start_server(state)
        tg_state = _MockTelegramState()
        tg_state.updates_batches = [
            [],
            [{"update_id": 100, "message": {"chat": {"id": 555666}, "text": "654321"}}],
        ]
        tg_server, tg_base = _start_mock_telegram(tg_state)
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp = Path(tmpdir)
                cfg = spp.load_config(spp.EXAMPLE_CONFIG_PATH)
                cfg["url"] = base_url
                cfg["headless"] = True
                cfg["telegram_api_base"] = tg_base
                cfg["otp_wait_seconds"] = 20

                with mock.patch.object(spp, "PROFILE_DIR", tmp / "profile"), mock.patch.object(
                    spp, "LOG_DIR", tmp / "logs"
                ), mock.patch.object(spp, "notify_macos"), mock.patch.dict(
                    os.environ,
                    {
                        "SAHI_PIN": "4321",
                        "TELEGRAM_BOT_TOKEN": "FAKE_TOKEN",
                        "TELEGRAM_CHAT_ID": "555666",
                    },
                    clear=False,
                ):
                    code = spp.run_automation(spp.parse_args(["--force"]), cfg)

                self.assertEqual(code, spp.EXIT_OK)
                self.assertEqual(state.saved_pnl, {"stop": "-3000"})
                joined = "\n".join(m["text"] for m in tg_state.sent_messages)
                self.assertIn("requested an OTP", joined)
                self.assertIn("OTP accepted", joined)
                self.assertIn("-₹3,000", joined)
        finally:
            tg_server.shutdown()
            tg_server.server_close()
            server.shutdown()
            server.server_close()

    def test_e2e_delayed_spa_dialog_and_same_screen_phone_pin(self) -> None:
        state = MockSahiState(require_otp=False, api_account_value=400000.0)
        server, base_url = _start_server(state)
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp = Path(tmpdir)
                cfg = spp.load_config(spp.EXAMPLE_CONFIG_PATH)
                cfg["url"] = f"{base_url}/spa"
                cfg["headless"] = True
                cfg["enable_kill_switch"] = True

                with mock.patch.object(spp, "PROFILE_DIR", tmp / "profile"), mock.patch.object(
                    spp, "LOG_DIR", tmp / "logs"
                ), mock.patch.object(spp, "notify_macos"), mock.patch.dict(
                    os.environ, {"SAHI_PHONE": "9876543210", "SAHI_PIN": "2468"}, clear=False
                ):
                    code = spp.run_automation(spp.parse_args(["--force"]), cfg)

                self.assertEqual(code, spp.EXIT_OK)
                self.assertEqual(state.submitted_phone, "9876543210")
                self.assertEqual(state.submitted_pin, "2468")
                self.assertEqual(state.saved_pnl, {"stop": "-4000", "kill": True})
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
