"""Comprehensive unit tests for sahi_pnl_protect.py."""

from __future__ import annotations

import datetime as dt
import json
import math
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import sahi_pnl_protect as spp


def make_default_config() -> dict:
    return spp.load_config(spp.EXAMPLE_CONFIG_PATH)


class FakeLocator:
    """Minimal Playwright Locator stub for unit tests."""

    def __init__(
        self,
        *,
        visible: bool = True,
        text: str = "",
        checked: bool = False,
        items: list["FakeLocator"] | None = None,
    ) -> None:
        self._visible = visible
        self._text = text
        self._checked = checked
        self._items = items
        self.clicked = 0
        self.filled_values: list[str] = []
        self.parent_map: dict[str, "FakeLocator"] = {}

    def count(self) -> int:
        if self._items is not None:
            return len(self._items)
        return 1 if self._visible else 0

    def nth(self, idx: int) -> "FakeLocator":
        if self._items is not None:
            return self._items[idx]
        return self

    @property
    def first(self) -> "FakeLocator":
        return self.nth(0)

    def is_visible(self, timeout: int = 1500) -> bool:  # noqa: ARG002
        return self._visible

    def click(self) -> None:
        self.clicked += 1

    def fill(self, value: str) -> None:
        self.filled_values.append(value)

    def inner_text(self) -> str:
        return self._text

    def is_checked(self) -> bool:
        return self._checked

    def check(self) -> None:
        self._checked = True

    def locator(self, selector: str) -> "FakeLocator":
        return self.parent_map.get(selector, FakeLocator(visible=False))


class FakePage:
    """Minimal Playwright Page stub for unit tests."""

    def __init__(self) -> None:
        self.url = "https://web.sahi.com"
        self.locators: dict[str, FakeLocator] = {}
        self.text_locators: dict[str, FakeLocator] = {}
        self.goto_calls: list[str] = []
        self.goto_side_effects: list[Exception | None] = []
        self.screenshots: list[str] = []
        self.waits: list[int] = []
        self.listeners: dict[str, list] = {}
        self.step_callbacks: list = []

    def on(self, event: str, handler) -> None:
        self.listeners.setdefault(event, []).append(handler)

    def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 45000) -> None:  # noqa: ARG002
        self.goto_calls.append(url)
        if self.goto_side_effects:
            effect = self.goto_side_effects.pop(0)
            if effect is not None:
                raise effect

    def wait_for_timeout(self, ms: int) -> None:
        self.waits.append(ms)
        if self.step_callbacks:
            cb = self.step_callbacks.pop(0)
            cb()

    def locator(self, selector: str) -> FakeLocator:
        return self.locators.get(selector, FakeLocator(visible=False))

    def get_by_text(self, text: str, exact: bool = False) -> FakeLocator:  # noqa: ARG002
        return self.text_locators.get(text, FakeLocator(visible=False))

    def screenshot(self, path: str) -> None:
        self.screenshots.append(path)


class TestParsingAndMath(unittest.TestCase):
    def test_parse_inr_amount_standard_formats(self) -> None:
        self.assertEqual(spp.parse_inr_amount("₹ 1,25,432.50"), 125432.50)
        self.assertEqual(spp.parse_inr_amount("Rs. -2,500"), -2500.0)
        self.assertEqual(spp.parse_inr_amount("INR 5,00,000"), 500000.0)
        self.assertEqual(spp.parse_inr_amount("-₹1,234.56"), -1234.56)
        self.assertEqual(spp.parse_inr_amount("₹ -1,234.56"), -1234.56)
        self.assertEqual(spp.parse_inr_amount("98765"), 98765.0)

    def test_parse_inr_amount_multiline_with_distractor_numbers(self) -> None:
        self.assertEqual(
            spp.parse_inr_amount("Account Value (T-1)\n₹ 2,50,000.00"),
            250000.0,
        )
        self.assertEqual(
            spp.parse_inr_amount("Day 1 Margin\nRs. 45,100"),
            45100.0,
        )
        self.assertEqual(
            spp.parse_inr_amount("Account Value (T-1)\n2,50,000.00 INR"),
            250000.0,
        )
        self.assertEqual(
            spp.parse_inr_amount("12,500 Rs."),
            12500.0,
        )

    def test_parse_inr_amount_invalid_inputs(self) -> None:
        self.assertIsNone(spp.parse_inr_amount(""))
        self.assertIsNone(spp.parse_inr_amount("N/A"))
        self.assertIsNone(spp.parse_inr_amount("--"))
        self.assertIsNone(spp.parse_inr_amount(None))  # type: ignore[arg-type]

    def test_compute_pnl_protect_limits(self) -> None:
        self.assertEqual(spp.compute_pnl_protect_limits(100000.0), (1000, None))
        self.assertEqual(spp.compute_pnl_protect_limits(250000.0, 1.0, 2.0), (2500, 5000))
        self.assertEqual(spp.compute_pnl_protect_limits(50.0, 1.0), (1, None))
        self.assertEqual(spp.compute_pnl_protect_limits(100000.0, 1.0, 0.0), (1000, None))

    def test_compute_pnl_protect_limits_validation(self) -> None:
        with self.assertRaises(ValueError):
            spp.compute_pnl_protect_limits(0)
        with self.assertRaises(ValueError):
            spp.compute_pnl_protect_limits(-1000)
        with self.assertRaises(ValueError):
            spp.compute_pnl_protect_limits(100000, risk_percent=0)
        with self.assertRaises(ValueError):
            spp.compute_pnl_protect_limits(100000, risk_percent=-1)
        with self.assertRaises(ValueError):
            spp.compute_pnl_protect_limits(100000, risk_percent=1.0, profit_target_percent=-0.5)
        with self.assertRaises(ValueError):
            spp.compute_pnl_protect_limits(math.nan)

    def test_format_inr(self) -> None:
        self.assertEqual(spp.format_inr(500), "₹500")
        self.assertEqual(spp.format_inr(1000), "₹1,000")
        self.assertEqual(spp.format_inr(125432.4), "₹1,25,432")
        self.assertEqual(spp.format_inr(-1234567), "-₹12,34,567")


class TestConfigAndCalendar(unittest.TestCase):
    def test_is_trading_day(self) -> None:
        cfg = {
            "skip_weekends": True,
            "nse_holidays": ["2026-12-25", " 2026-01-26 "],
        }
        # Wednesday
        self.assertTrue(spp.is_trading_day(dt.date(2026, 12, 9), cfg)[0])
        # Saturday & Sunday
        self.assertFalse(spp.is_trading_day(dt.date(2026, 12, 12), cfg)[0])
        self.assertFalse(spp.is_trading_day(dt.date(2026, 12, 13), cfg)[0])
        # Holiday
        self.assertFalse(spp.is_trading_day(dt.date(2026, 12, 25), cfg)[0])
        self.assertFalse(spp.is_trading_day(dt.date(2026, 1, 26), cfg)[0])
        # Force overrides weekend and holiday
        self.assertTrue(spp.is_trading_day(dt.date(2026, 12, 12), cfg, force=True)[0])
        self.assertTrue(spp.is_trading_day(dt.date(2026, 12, 25), cfg, force=True)[0])
        # skip_weekends=False
        cfg_weekends = {"skip_weekends": False, "nse_holidays": []}
        self.assertTrue(spp.is_trading_day(dt.date(2026, 12, 12), cfg_weekends)[0])

    def test_load_config_merge_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            custom_cfg = Path(tmpdir) / "custom.json"
            custom_cfg.write_text(
                json.dumps({"risk_percent": 1.5, "selectors": {"funds_nav": ["a#custom"]}}),
                encoding="utf-8",
            )
            loaded = spp.load_config(custom_cfg)
            self.assertEqual(loaded["risk_percent"], 1.5)
            self.assertEqual(loaded["selectors"]["funds_nav"], ["a#custom"])
            # Inherited from config.example.json
            self.assertIn("logged_in_markers", loaded["selectors"])
            self.assertEqual(loaded["url"], "https://web.sahi.com")

            missing_custom = Path(tmpdir) / "does_not_exist.json"
            with self.assertRaises(FileNotFoundError):
                spp.load_config(missing_custom)

        # Missing default config.json falls back to config.example.json
        with tempfile.TemporaryDirectory() as tmpdir2:
            missing_default = Path(tmpdir2) / "config.json"
            with mock.patch.object(spp, "DEFAULT_CONFIG_PATH", missing_default):
                fallback = spp.load_config(missing_default)
                self.assertEqual(fallback["url"], "https://web.sahi.com")


class TestJsonAndNetworkRecorder(unittest.TestCase):
    def test_search_json_for_keys(self) -> None:
        payload = {
            "status": "ok",
            "data": {
                "Account_Value": 0,
                "nested": [{"Available_Margin": "₹ 3,45,000.25"}],
            },
        }
        val = spp.search_json_for_keys(payload, ["account_value", "available_margin"])
        self.assertEqual(val, 345000.25)
        self.assertIsNone(spp.search_json_for_keys({"foo": 100}, ["account_value"]))
        # Ignores booleans and non-finite floats
        self.assertIsNone(spp.search_json_for_keys({"account_value": True}, ["account_value"]))
        self.assertIsNone(spp.search_json_for_keys({"account_value": float("inf")}, ["account_value"]))
        # Respects global key priority across nested objects
        nested_priority = {
            "wallet": {"available_cash": 10000},
            "summary": {"account_value": 500000},
        }
        self.assertEqual(
            spp.search_json_for_keys(nested_priority, ["account_value", "available_cash"]),
            500000.0,
        )

    def test_network_recorder_filtering(self) -> None:
        rec = spp.NetworkRecorder(["account_value"], inspect_mode=True)

        non_sahi = SimpleNamespace(
            headers={"content-type": "application/json"},
            url="https://example.com/api",
            status=200,
            json=lambda: {"account_value": 999999},
        )
        non_json = SimpleNamespace(
            headers={"content-type": "text/html"},
            url="https://api.sahi.com/funds",
            status=200,
            json=lambda: {"account_value": 999999},
        )
        bad_json = SimpleNamespace(
            headers={"content-type": "application/json"},
            url="https://api.sahi.com/broken",
            status=500,
            json=mock.Mock(side_effect=ValueError("bad json")),
        )
        good = SimpleNamespace(
            headers={"content-type": "application/json; charset=utf-8"},
            url="https://api.sahi.com/v1/funds",
            status=200,
            json=lambda: {"account_value": 150000},
        )

        rec.handle_response(non_sahi)
        rec.handle_response(non_json)
        rec.handle_response(bad_json)
        self.assertIsNone(rec.captured_value)
        self.assertEqual(len(rec.api_snapshots), 0)

        rec.handle_response(good)
        self.assertEqual(rec.captured_value, 150000.0)
        self.assertEqual(len(rec.api_snapshots), 1)

    def test_network_recorder_key_priority_override(self) -> None:
        rec = spp.NetworkRecorder(["account_value", "available_cash"])
        low_prio = SimpleNamespace(
            headers={"content-type": "application/json"},
            url="https://api.sahi.com/v1/profile",
            status=200,
            json=lambda: {"available_cash": 12000},
        )
        high_prio = SimpleNamespace(
            headers={"content-type": "application/json"},
            url="https://api.sahi.com/v1/funds",
            status=200,
            json=lambda: {"account_value": 275000},
        )
        low_prio_later = SimpleNamespace(
            headers={"content-type": "application/json"},
            url="https://api.sahi.com/v1/wallet",
            status=200,
            json=lambda: {"available_cash": 9999},
        )
        rec.handle_response(low_prio)
        self.assertEqual(rec.captured_value, 12000.0)
        rec.handle_response(high_prio)
        self.assertEqual(rec.captured_value, 275000.0)
        rec.handle_response(low_prio_later)
        self.assertEqual(rec.captured_value, 275000.0)


class TestLoginAndDomHelpers(unittest.TestCase):
    def test_enter_pin_single_and_split_inputs(self) -> None:
        page = FakePage()
        single = FakeLocator(visible=True)
        page.locators["input[type='password']"] = single
        self.assertTrue(spp.enter_pin(page, "1234", ["input[type='password']"]))
        self.assertEqual(single.filled_values, ["1234"])

        page2 = FakePage()
        boxes = [FakeLocator(visible=True) for _ in range(4)]
        page2.locators["input[name='pin']"] = FakeLocator(items=boxes)
        self.assertTrue(spp.enter_pin(page2, "5678", ["input[name='pin']"]))
        self.assertEqual([b.filled_values for b in boxes], [["5"], ["6"], ["7"], ["8"]])

        self.assertFalse(spp.enter_pin(FakePage(), "1234", ["input[name='pin']"]))

    def test_navigate_with_retry(self) -> None:
        page = FakePage()
        page.goto_side_effects = [RuntimeError("ERR_INTERNET_DISCONNECTED"), None]
        spp.navigate_with_retry(page, "https://web.sahi.com", retries=3, delay_ms=10)
        self.assertEqual(len(page.goto_calls), 2)

        page_fail = FakePage()
        page_fail.goto_side_effects = [RuntimeError("net1"), RuntimeError("net2")]
        with self.assertRaises(RuntimeError):
            spp.navigate_with_retry(page_fail, "https://web.sahi.com", retries=2, delay_ms=10)

    def test_ensure_logged_in_already_authenticated(self) -> None:
        cfg = make_default_config()
        page = FakePage()
        page.locators["text=Positions"] = FakeLocator(visible=True)
        self.assertTrue(spp.ensure_logged_in(page, cfg, None, None, interactive_otp=False))

    def test_ensure_logged_in_pin_flow(self) -> None:
        cfg = make_default_config()
        page = FakePage()
        pin_input = FakeLocator(visible=True)
        submit_btn = FakeLocator(visible=True)
        page.locators["input[type='password']"] = pin_input
        page.locators["button[type='submit']"] = submit_btn

        def mark_logged_in() -> None:
            page.locators["text=Positions"] = FakeLocator(visible=True)

        # Second wait_for_timeout happens right after PIN submit
        page.step_callbacks = [lambda: None, mark_logged_in]
        self.assertTrue(spp.ensure_logged_in(page, cfg, None, "4321", interactive_otp=False))
        self.assertEqual(pin_input.filled_values, ["4321"])
        self.assertEqual(submit_btn.clicked, 1)

    def test_ensure_logged_in_same_screen_phone_and_pin(self) -> None:
        cfg = make_default_config()
        page = FakePage()
        phone_input = FakeLocator(visible=True)
        pin_input = FakeLocator(visible=True)
        submit_btn = FakeLocator(visible=True)
        page.locators["input[type='tel']"] = phone_input
        page.locators["input[type='password']"] = pin_input
        page.locators["button[type='submit']"] = submit_btn

        def mark_logged_in() -> None:
            page.locators["text=Positions"] = FakeLocator(visible=True)

        page.step_callbacks = [lambda: None, mark_logged_in]
        self.assertTrue(spp.ensure_logged_in(page, cfg, "9876543210", "4321", interactive_otp=False))
        self.assertEqual(phone_input.filled_values, ["9876543210"])
        self.assertEqual(pin_input.filled_values, ["4321"])
        # Submit button should be clicked ONLY ONCE after both phone and PIN are filled
        self.assertEqual(submit_btn.clicked, 1)

    @mock.patch("sahi_pnl_protect.get_telegram_credentials", return_value=(None, None))
    @mock.patch("sahi_pnl_protect.notify_macos")
    def test_ensure_logged_in_otp_noninteractive_fails(
        self, mock_notify: mock.Mock, mock_tg: mock.Mock  # noqa: ARG002
    ) -> None:
        cfg = make_default_config()
        page = FakePage()
        page.locators["text=/enter otp/i"] = FakeLocator(visible=True)
        self.assertFalse(spp.ensure_logged_in(page, cfg, None, "4321", interactive_otp=False))
        mock_notify.assert_called_once()

    @mock.patch("sahi_pnl_protect.ensure_logged_in", return_value=True)
    @mock.patch("sahi_pnl_protect.notify_telegram")
    @mock.patch("sahi_pnl_protect.compute_wait_until_seconds", side_effect=[30.0, 0.0])
    def test_wait_for_apply_window_waits_then_refreshes(
        self,
        mock_wait: mock.Mock,
        mock_tg: mock.Mock,
        mock_login: mock.Mock,
    ) -> None:
        cfg = make_default_config()
        page = FakePage()
        rec = spp.NetworkRecorder(["account_value"])
        rec.captured_value = 1000.0
        ok = spp._wait_for_apply_window(
            page, cfg, rec, "09:15:05", None, "2204", interactive_otp=False
        )
        self.assertTrue(ok)
        self.assertIsNone(rec.captured_value)
        mock_tg.assert_called_once()
        mock_login.assert_called_once()
        self.assertGreaterEqual(mock_wait.call_count, 2)

    def test_extract_account_value_api_selector_and_label(self) -> None:
        cfg = make_default_config()
        page = FakePage()
        rec = spp.NetworkRecorder(["account_value"])
        rec.captured_value = 225000.0
        self.assertEqual(spp.extract_account_value(page, cfg, rec), 225000.0)

        # DOM selector fallback
        rec2 = spp.NetworkRecorder(["account_value"])
        page2 = FakePage()
        page2.locators["[data-testid*='account-value' i]"] = FakeLocator(
            visible=True, text="₹ 1,80,500.00"
        )
        self.assertEqual(spp.extract_account_value(page2, cfg, rec2), 180500.0)

        # Label parent fallback
        page3 = FakePage()
        label = FakeLocator(visible=True, text="Account Value")
        label.parent_map["xpath=.."] = FakeLocator(visible=True, text="Account Value (T-1)\n₹ 3,00,000")
        page3.text_locators["Account Value"] = label
        self.assertEqual(spp.extract_account_value(page3, cfg, rec2), 300000.0)

    def test_apply_pnl_protect_dry_run_and_live(self) -> None:
        cfg = make_default_config()
        cfg["enable_kill_switch"] = True

        with tempfile.TemporaryDirectory() as tmpdir, mock.patch.object(
            spp, "LOG_DIR", Path(tmpdir)
        ):
            page = FakePage()
            pos_nav = FakeLocator(visible=True)
            open_btn = FakeLocator(visible=True)
            accept_btn = FakeLocator(visible=True)
            checkbox = FakeLocator(visible=True, checked=False)
            stop_input = FakeLocator(visible=True)
            target_input = FakeLocator(visible=True)
            ks_toggle = FakeLocator(visible=True, checked=False)
            save_btn = FakeLocator(visible=True)

            page.locators["a:has-text('Positions')"] = pos_nav
            page.locators["button:has-text('Set P&L Protect')"] = open_btn
            page.locators["button:has-text('Agree')"] = accept_btn
            page.locators["input[type='checkbox']"] = checkbox
            page.locators["input[name*='stop' i]"] = stop_input
            page.locators["input[name*='target' i]"] = target_input
            page.locators["input[type='checkbox'][name*='kill' i]"] = ks_toggle
            page.locators["button:has-text('Save')"] = save_btn

            ok_dry = spp.apply_pnl_protect(page, cfg, 2000, 4000, dry_run=True)
            self.assertTrue(ok_dry)
            self.assertEqual(stop_input.filled_values, ["-2000"])
            self.assertEqual(target_input.filled_values, ["4000"])
            self.assertTrue(checkbox.is_checked())
            self.assertEqual(ks_toggle.clicked, 1)
            self.assertEqual(save_btn.clicked, 0)

            cfg_pos = dict(cfg, pnl_stop_negative=False)
            ok_live = spp.apply_pnl_protect(page, cfg_pos, 2000, None, dry_run=False)
            self.assertTrue(ok_live)
            self.assertEqual(stop_input.filled_values[-1], "2000")
            self.assertEqual(save_btn.clicked, 1)

            # Kill switch already checked should NOT be clicked (would toggle off)
            ks_toggle_on = FakeLocator(visible=True, checked=True)
            page.locators["input[type='checkbox'][name*='kill' i]"] = ks_toggle_on
            self.assertTrue(spp.apply_pnl_protect(page, cfg, 2000, None, dry_run=True))
            self.assertEqual(ks_toggle_on.clicked, 0)

    def test_get_credentials_env_precedence(self) -> None:
        with mock.patch.dict(
            "os.environ", {"SAHI_PHONE": "9999999999", "SAHI_PIN": "1234"}, clear=False
        ):
            self.assertEqual(spp.get_credentials(), ("9999999999", "1234"))

        with mock.patch.dict("os.environ", {}, clear=True), mock.patch(
            "sahi_pnl_protect.get_keychain_secret", side_effect=["8888888888", "5678"]
        ):
            self.assertEqual(spp.get_credentials(), ("8888888888", "5678"))

    def test_extract_sahi_limits_rupees(self) -> None:
        self.assertIsNone(spp.extract_sahi_limits_rupees({}))
        self.assertEqual(
            spp.extract_sahi_limits_rupees(
                {"limits": {"cash_intraday_fno_selling": {"paise": 25000050}}}
            ),
            250000.50,
        )
        self.assertEqual(
            spp.extract_sahi_limits_rupees(
                {"limits": {"cash_intraday_fno_selling": {"paise": 0}}}
            ),
            0.0,
        )
        self.assertEqual(
            spp.extract_sahi_limits_rupees(
                {
                    "limits": {
                        "cash_intraday_fno_selling": {"paise": 0},
                        "stock_delivery": {"paise": 100000},
                    }
                }
            ),
            1000.0,
        )

    def test_dismiss_risk_disclosure_clicks_if_visible(self) -> None:
        cfg = make_default_config()
        page = FakePage()
        btn = FakeLocator(visible=True)
        page.locators["flt-semantics[role='button']:has-text('I understand')"] = btn
        spp._dismiss_risk_disclosure(page, cfg["selectors"])
        self.assertEqual(btn.clicked, 1)


class TestMainAndExitCodes(unittest.TestCase):
    @mock.patch("sahi_pnl_protect.notify_macos")
    def test_main_test_notify(self, mock_notify: mock.Mock) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, mock.patch.object(
            spp, "LOG_DIR", Path(tmpdir)
        ):
            code = spp.main(["--test-notify"])
            self.assertEqual(code, spp.EXIT_OK)
            mock_notify.assert_called_once()

    def test_run_automation_skips_holiday(self) -> None:
        cfg = make_default_config()
        args = spp.parse_args([])
        with mock.patch("sahi_pnl_protect.is_trading_day", return_value=(False, "holiday")):
            self.assertEqual(spp.run_automation(args, cfg), spp.EXIT_OK)

    @mock.patch("sahi_pnl_protect.notify_telegram")
    @mock.patch("sahi_pnl_protect.notify_macos")
    def test_run_automation_missing_pin(self, mock_notify: mock.Mock, mock_tg: mock.Mock) -> None:
        cfg = make_default_config()
        args = spp.parse_args(["--force"])
        with mock.patch("sahi_pnl_protect.get_credentials", return_value=(None, None)):
            self.assertEqual(spp.run_automation(args, cfg), spp.EXIT_ERROR)
            mock_notify.assert_called_once()
            mock_tg.assert_called_once()

    @mock.patch("sahi_pnl_protect.notify_macos")
    def test_main_invalid_config_returns_exit_error(self, mock_notify: mock.Mock) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, mock.patch.object(
            spp, "LOG_DIR", Path(tmpdir)
        ):
            bad_cfg = Path(tmpdir) / "bad.json"
            bad_cfg.write_text("{invalid json", encoding="utf-8")
            code = spp.main(["--config", str(bad_cfg)])
            self.assertEqual(code, spp.EXIT_ERROR)
            mock_notify.assert_called_once()
            missing_cfg = Path(tmpdir) / "missing.json"
            mock_notify.reset_mock()
            code2 = spp.main(["--config", str(missing_cfg)])
            self.assertEqual(code2, spp.EXIT_ERROR)
            mock_notify.assert_called_once()
            for handler in list(spp.LOGGER.handlers):
                handler.close()
            spp.LOGGER.handlers.clear()

    def test_compute_wait_until_seconds(self) -> None:
        base = dt.datetime(2026, 12, 11, 9, 14, 0)
        self.assertEqual(spp.compute_wait_until_seconds("09:15:05", now=base), 65.0)
        self.assertEqual(
            spp.compute_wait_until_seconds("09:15:05", now=dt.datetime(2026, 12, 11, 9, 16, 0)),
            0.0,
        )
        self.assertEqual(
            spp.compute_wait_until_seconds("09:15:05", now=dt.datetime(2026, 12, 11, 1, 20, 0)),
            0.0,
        )
        with self.assertRaises(ValueError):
            spp.compute_wait_until_seconds("invalid", now=base)

    def test_sync_chrome_profile_if_newer(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            src_data = root / "chrome"
            src_prof = src_data / "Default"
            (src_prof / "IndexedDB" / "https_web.sahi.com_0.indexeddb.leveldb").mkdir(parents=True)
            (src_prof / "IndexedDB" / "https_web.sahi.com_0.indexeddb.leveldb" / "001.ldb").write_text("new")
            (src_prof / "Cookies").write_text("cookie-data")
            (src_data / "Local State").write_text("{}")

            dst_root = root / "bot_profile"
            with mock.patch("sys.platform", "darwin"):
                synced = spp.sync_chrome_profile_if_newer(
                    "Default", chrome_user_data_dir=src_data, target_profile_root=dst_root
                )
                self.assertTrue(synced)
                self.assertTrue((dst_root / "Default" / "Cookies").exists())
                # Second sync immediately should be skipped since mtimes match
                synced_again = spp.sync_chrome_profile_if_newer(
                    "Default", chrome_user_data_dir=src_data, target_profile_root=dst_root
                )
                self.assertFalse(synced_again)

    @mock.patch("sahi_pnl_protect.sync_chrome_profile_if_newer")
    @mock.patch("sahi_pnl_protect.time.sleep")
    @mock.patch("sahi_pnl_protect.run_automation", side_effect=[spp.EXIT_ERROR, spp.EXIT_OK])
    def test_run_with_retries_recovers(
        self, mock_run: mock.Mock, mock_sleep: mock.Mock, mock_sync: mock.Mock
    ) -> None:
        cfg = make_default_config()
        args = spp.parse_args(["--retries", "2", "--retry-delay-seconds", "5"])
        self.assertEqual(spp.run_with_retries(args, cfg), spp.EXIT_OK)
        self.assertEqual(mock_run.call_count, 2)
        mock_sleep.assert_called_once()
        mock_sync.assert_called_once()

    @mock.patch("sahi_pnl_protect.time.sleep")
    @mock.patch("sahi_pnl_protect.run_automation", return_value=spp.EXIT_OTP_REQUIRED)
    def test_run_with_retries_does_not_retry_otp(self, mock_run: mock.Mock, mock_sleep: mock.Mock) -> None:
        cfg = make_default_config()
        args = spp.parse_args(["--retries", "2"])
        self.assertEqual(spp.run_with_retries(args, cfg), spp.EXIT_OTP_REQUIRED)
        self.assertEqual(mock_run.call_count, 1)
        mock_sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
