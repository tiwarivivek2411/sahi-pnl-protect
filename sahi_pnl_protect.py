#!/usr/bin/env python3
"""Automate Sahi (web.sahi.com) PIN login and daily 1% P&L Protect setup."""

from __future__ import annotations

import argparse
import datetime as dt
import getpass
import json
import logging
import logging.handlers
import math
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

import telegram_bot

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"
EXAMPLE_CONFIG_PATH = BASE_DIR / "config.example.json"
PROFILE_DIR = BASE_DIR / ".browser-profile"
LOG_DIR = BASE_DIR / "logs"

KEYCHAIN_SERVICE = "com.sahi.pnlprotect"
KEYCHAIN_PIN_ACCOUNT = "sahi_pin"
KEYCHAIN_PHONE_ACCOUNT = "sahi_phone"
KEYCHAIN_TG_TOKEN_ACCOUNT = "telegram_bot_token"
KEYCHAIN_TG_CHAT_ACCOUNT = "telegram_chat_id"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_OTP_REQUIRED = 2

LOGGER = logging.getLogger("sahi_pnl_protect")


def setup_logging(verbose: bool = False) -> None:
    """Configure console and rotating file logging."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_file = LOG_DIR / "sahi_protect.log"
    level = logging.DEBUG if verbose else logging.INFO

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)

    file_handler = logging.handlers.RotatingFileHandler(
        log_file, maxBytes=1_000_000, backupCount=5, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)

    LOGGER.setLevel(level)
    for existing in list(LOGGER.handlers):
        existing.close()
    LOGGER.handlers.clear()
    LOGGER.addHandler(stream_handler)
    LOGGER.addHandler(file_handler)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge override dictionary into base dictionary."""
    merged: dict[str, Any] = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_config(config_path: Path) -> dict[str, Any]:
    """Load config.json merged over config.example.json defaults."""
    if config_path != DEFAULT_CONFIG_PATH and not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    defaults: dict[str, Any] = {}
    if EXAMPLE_CONFIG_PATH.exists():
        with EXAMPLE_CONFIG_PATH.open("r", encoding="utf-8") as handle:
            defaults = json.load(handle)

    if config_path.exists():
        with config_path.open("r", encoding="utf-8") as handle:
            user_cfg = json.load(handle)
        return _deep_merge(defaults, user_cfg) if defaults else user_cfg

    if defaults:
        return defaults
    raise FileNotFoundError(f"Neither {config_path} nor {EXAMPLE_CONFIG_PATH} exists")


def is_trading_day(
    today: Optional[dt.date], config: dict[str, Any], force: bool = False
) -> tuple[bool, str]:
    """Return (should_run, reason) based on weekends and configured NSE holidays."""
    if force:
        return True, "forced via --force"

    current = today or dt.date.today()
    if config.get("skip_weekends", True) and current.weekday() >= 5:
        return False, f"{current.isoformat()} is a weekend"

    holidays = {str(item).strip() for item in config.get("nse_holidays", []) if str(item).strip()}
    if current.isoformat() in holidays:
        return False, f"{current.isoformat()} is a configured NSE holiday"

    return True, f"{current.isoformat()} is a trading day"


def parse_inr_amount(raw: str) -> Optional[float]:
    """Parse INR strings like '₹ 1,25,432.50', 'Rs. -2,500', or '2,50,000 INR' into a float."""
    if not raw or not isinstance(raw, str):
        return None

    cleaned = raw.replace(",", "").strip()
    prefix_match = re.search(
        r"(-)?\s*(?:₹|Rs\.?|INR)\s*(-)?\s*(\d+(?:\.\d+)?)",
        cleaned,
        flags=re.IGNORECASE,
    )
    if prefix_match:
        sign = "-" if (prefix_match.group(1) or prefix_match.group(2)) else ""
        number_str = f"{sign}{prefix_match.group(3)}"
    else:
        suffix_match = re.search(
            r"(-?\d+(?:\.\d+)?)\s*(?:₹|Rs\.?|INR)\b",
            cleaned,
            flags=re.IGNORECASE,
        )
        if suffix_match:
            number_str = suffix_match.group(1)
        else:
            match = re.search(r"-?\d+(?:\.\d+)?", cleaned)
            if not match:
                return None
            number_str = match.group(0)

    try:
        val = float(number_str)
        return val if math.isfinite(val) else None
    except ValueError:
        return None


def compute_pnl_protect_limits(
    account_value: float,
    risk_percent: float = 1.0,
    profit_target_percent: Optional[float] = None,
) -> tuple[int, Optional[int]]:
    """Compute P&L Stop (positive magnitude) and optional Profit Target in ₹1 steps."""
    if not math.isfinite(account_value) or account_value <= 0:
        raise ValueError(f"Account value must be finite and positive, got {account_value}")
    if not math.isfinite(risk_percent) or risk_percent <= 0:
        raise ValueError(f"Risk percent must be finite and positive, got {risk_percent}")
    if profit_target_percent is not None:
        if not math.isfinite(profit_target_percent) or profit_target_percent < 0:
            raise ValueError(
                f"Profit target percent must be finite and non-negative, got {profit_target_percent}"
            )

    stop_amount = max(1, round(account_value * (risk_percent / 100.0)))
    target_amount: Optional[int] = None
    if profit_target_percent is not None and profit_target_percent > 0:
        target_amount = max(1, round(account_value * (profit_target_percent / 100.0)))
    return stop_amount, target_amount


def format_inr(amount: float) -> str:
    """Format a number with Indian-style grouping for readable notifications."""
    sign = "-" if amount < 0 else ""
    whole = round(abs(amount))
    s = str(whole)
    if len(s) <= 3:
        return f"{sign}₹{s}"
    last3 = s[-3:]
    rest = s[:-3]
    groups = []
    while len(rest) > 2:
        groups.append(rest[-2:])
        rest = rest[:-2]
    if rest:
        groups.append(rest)
    grouped = ",".join(reversed(groups)) + "," + last3
    return f"{sign}₹{grouped}"


def notify_macos(title: str, message: str) -> None:
    """Send a native macOS notification banner using osascript."""
    if sys.platform != "darwin":
        return
    safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
    safe_msg = message.replace("\\", "\\\\").replace('"', '\\"')
    script = f'display notification "{safe_msg}" with title "{safe_title}"'
    try:
        subprocess.run(
            ["osascript", "-e", script],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


def get_keychain_secret(account: str) -> Optional[str]:
    """Read a secret from macOS Keychain via the `security` CLI."""
    if sys.platform != "darwin":
        return None
    result = subprocess.run(
        [
            "security",
            "find-generic-password",
            "-s",
            KEYCHAIN_SERVICE,
            "-a",
            account,
            "-w",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        secret = result.stdout.strip()
        return secret or None
    return None


def save_keychain_secret(account: str, value: str) -> None:
    """Store or update a secret in macOS Keychain."""
    if sys.platform != "darwin":
        raise RuntimeError("macOS Keychain is only available on macOS")
    subprocess.run(
        [
            "security",
            "add-generic-password",
            "-U",
            "-s",
            KEYCHAIN_SERVICE,
            "-a",
            account,
            "-w",
            value,
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def get_credentials() -> tuple[Optional[str], Optional[str]]:
    """Retrieve (phone, pin) from environment variables or macOS Keychain."""
    phone = os.environ.get("SAHI_PHONE") or get_keychain_secret(KEYCHAIN_PHONE_ACCOUNT)
    pin = os.environ.get("SAHI_PIN") or get_keychain_secret(KEYCHAIN_PIN_ACCOUNT)
    return phone, pin


def get_telegram_credentials() -> tuple[Optional[str], Optional[str]]:
    """Retrieve (bot_token, chat_id) from environment variables or macOS Keychain."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or get_keychain_secret(KEYCHAIN_TG_TOKEN_ACCOUNT)
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or get_keychain_secret(KEYCHAIN_TG_CHAT_ACCOUNT)
    return token, chat_id


def notify_telegram(config: dict[str, Any], message: str) -> bool:
    """Send a Telegram status message if Telegram credentials are configured."""
    token, chat_id = get_telegram_credentials()
    if not token or not chat_id:
        return False
    api_base = str(config.get("telegram_api_base", telegram_bot.TELEGRAM_API_BASE))
    return telegram_bot.send_telegram_message(token, chat_id, message, api_base=api_base)


def _find_visible_now(search_root: Any, selectors: list[str]) -> Any:
    """Return the first currently visible locator matching any selector without waiting."""
    for selector in selectors:
        locator = search_root.locator(selector)
        try:
            count = locator.count()
            for idx in range(min(count, 10)):
                candidate = locator.nth(idx)
                if candidate.is_visible():
                    return candidate
        except Exception:
            continue
    return None


def find_first_visible(
    page: Any,
    selectors: list[str],
    timeout_ms: int = 1500,
    wait: bool = False,
    scope: Any = None,
) -> Any:
    """Return the first visible Playwright locator matching any selector in the list."""
    search_root = scope if scope is not None else page
    found = _find_visible_now(search_root, selectors)
    if found is not None or not wait or timeout_ms <= 0:
        return found

    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        page.wait_for_timeout(150)
        found = _find_visible_now(search_root, selectors)
        if found is not None:
            return found
    return None


def any_marker_visible(
    page: Any,
    selectors: list[str],
    timeout_ms: int = 1500,
    wait: bool = False,
    scope: Any = None,
) -> bool:
    """Return True if any selector matches a visible element."""
    return find_first_visible(page, selectors, timeout_ms=timeout_ms, wait=wait, scope=scope) is not None


def enter_pin(page: Any, pin: str, selectors: list[str]) -> bool:
    """Enter PIN whether the UI renders a single input or one input per digit."""
    for selector in selectors:
        locator = page.locator(selector)
        try:
            count = locator.count()
        except Exception:
            continue

        visible_inputs = []
        for idx in range(min(count, 12)):
            item = locator.nth(idx)
            try:
                if item.is_visible(timeout=1000):
                    visible_inputs.append(item)
            except Exception:
                continue

        if not visible_inputs:
            continue

        if len(visible_inputs) == len(pin) and len(pin) > 1:
            for box, digit in zip(visible_inputs, pin):
                box.click()
                box.fill(digit)
            return True

        _fill_text_input(page, visible_inputs[0], pin)
        return True
    return False


def search_json_for_keys_with_priority(
    payload: Any, target_keys: list[str]
) -> Optional[tuple[int, float]]:
    """Search JSON for target_keys in priority order, returning (priority_index, value)."""
    lowered_targets = [k.lower() for k in target_keys]

    def _find_key(node: Any, target_key: str) -> Optional[float]:
        if isinstance(node, dict):
            normalized = {str(k).lower(): v for k, v in node.items()}
            if target_key in normalized:
                val = normalized[target_key]
                if not isinstance(val, bool) and isinstance(val, (int, float)):
                    fval = float(val)
                    if math.isfinite(fval) and fval > 0:
                        return fval
                elif isinstance(val, str):
                    parsed = parse_inr_amount(val)
                    if parsed is not None and math.isfinite(parsed) and parsed > 0:
                        return parsed
            for value in node.values():
                found = _find_key(value, target_key)
                if found is not None:
                    return found
        elif isinstance(node, list):
            for item in node:
                found = _find_key(item, target_key)
                if found is not None:
                    return found
        return None

    for idx, key in enumerate(lowered_targets):
        found = _find_key(payload, key)
        if found is not None:
            return idx, found
    return None


def search_json_for_keys(payload: Any, target_keys: list[str]) -> Optional[float]:
    """Recursively search a JSON object for the first positive numeric value under target_keys."""
    result = search_json_for_keys_with_priority(payload, target_keys)
    return result[1] if result is not None else None


def _click_element(element: Any) -> None:
    """Click a locator, using force=True for Flutter semantics nodes that overlap."""
    try:
        is_flutter = element.evaluate("el => el.tagName === 'FLT-SEMANTICS'")
    except Exception:
        is_flutter = False
    if is_flutter:
        element.click(force=True)
    else:
        element.click()


def _enable_flutter_semantics(page: Any) -> None:
    """Activate Flutter Web accessibility semantics tree if present."""
    try:
        clicked = page.evaluate(
            "() => { const ph = document.querySelector('flt-semantics-placeholder'); "
            "if (ph) { ph.click(); return true; } return false; }"
        )
        if clicked:
            page.wait_for_timeout(1200)
    except Exception:
        pass


def extract_sahi_limits_rupees(payload: Any) -> Optional[float]:
    """Extract account balance in INR from Sahi's /api/v1/limits paise payload."""
    if not isinstance(payload, dict):
        return None
    limits = payload.get("limits")
    if not isinstance(limits, dict):
        return None

    candidates: list[float] = []
    for bucket_key in ("cash_intraday_fno_selling", "stock_delivery"):
        bucket = limits.get(bucket_key)
        if isinstance(bucket, dict):
            paise = bucket.get("paise")
            if not isinstance(paise, bool) and isinstance(paise, (int, float)) and math.isfinite(paise):
                if paise >= 0:
                    candidates.append(float(paise) / 100.0)
    return max(candidates) if candidates else None


class NetworkRecorder:
    """Capture Sahi JSON API responses to extract account value or aid --inspect."""

    def __init__(self, target_keys: list[str], inspect_mode: bool = False) -> None:
        self.target_keys = target_keys
        self.inspect_mode = inspect_mode
        self.captured_value: Optional[float] = None
        self.captured_priority: Optional[int] = None
        self.limits_rupees: Optional[float] = None
        self.api_snapshots: list[dict[str, Any]] = []

    def handle_response(self, response: Any) -> None:
        """Playwright response listener for JSON payloads."""
        try:
            content_type = response.headers.get("content-type", "")
            if "application/json" not in content_type.lower():
                return
            url = response.url
            if "sahi" not in url.lower():
                return
            data = response.json()
        except Exception:
            return

        if self.inspect_mode:
            self.api_snapshots.append({"url": response.url, "status": response.status, "json": data})

        limits_val = extract_sahi_limits_rupees(data)
        if limits_val is not None:
            self.limits_rupees = limits_val
            LOGGER.info("Captured Sahi limits balance from API (%s): %.2f", response.url, limits_val)

        match = search_json_for_keys_with_priority(data, self.target_keys)
        if match is not None:
            priority, value = match
            if self.captured_priority is None or priority < self.captured_priority:
                self.captured_priority = priority
                self.captured_value = value
                LOGGER.info("Captured account value from API (%s): %s", response.url, value)


def _latest_sahi_idb_mtime(profile_dir: Path) -> float:
    """Return latest mtime among Sahi IndexedDB files under profile_dir, or 0.0."""
    idb_dir = profile_dir / "IndexedDB"
    if not idb_dir.exists():
        return 0.0
    latest = 0.0
    for folder in idb_dir.glob("*sahi*"):
        if not folder.is_dir():
            continue
        for item in folder.rglob("*"):
            try:
                latest = max(latest, item.stat().st_mtime)
            except OSError:
                continue
    return latest


def sync_chrome_profile_if_newer(
    source_profile_name: Optional[str],
    chrome_user_data_dir: Optional[Path] = None,
    target_profile_root: Optional[Path] = None,
    force: bool = False,
) -> bool:
    """Sync Sahi Chrome session from source_profile_name if its Sahi state is newer."""
    if not source_profile_name or sys.platform != "darwin":
        return False

    src_root = chrome_user_data_dir or (Path.home() / "Library/Application Support/Google/Chrome")
    src_prof = src_root / source_profile_name
    if not src_prof.exists():
        return False

    dst_root = target_profile_root or PROFILE_DIR
    dst_prof = dst_root / "Default"
    marker_path = dst_root / ".last_sync_source_mtime"
    src_mtime = _latest_sahi_idb_mtime(src_prof)
    last_synced_src_mtime = 0.0
    if marker_path.exists():
        try:
            last_synced_src_mtime = float(marker_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            last_synced_src_mtime = 0.0

    if not force:
        if src_mtime <= 0.0 or src_mtime <= last_synced_src_mtime + 1.0:
            return False

    LOGGER.info(
        "Syncing newer Sahi session from Chrome profile '%s' into %s.",
        source_profile_name,
        dst_root,
    )
    if dst_root.exists():
        shutil.rmtree(dst_root, ignore_errors=True)
    dst_prof.mkdir(parents=True, exist_ok=True)

    if (src_root / "Local State").exists():
        shutil.copy2(src_root / "Local State", dst_root / "Local State")

    for name in (
        "Cookies",
        "Cookies-journal",
        "Cookies-wal",
        "Cookies-shm",
        "Preferences",
        "Secure Preferences",
    ):
        item = src_prof / name
        if item.exists():
            shutil.copy2(item, dst_prof / name)

    for folder in ("Local Storage", "Session Storage"):
        sp = src_prof / folder
        if sp.exists():
            shutil.copytree(sp, dst_prof / folder, ignore=shutil.ignore_patterns("LOCK", "*.lock"))

    idb_src = src_prof / "IndexedDB"
    if idb_src.exists():
        idb_dst = dst_prof / "IndexedDB"
        idb_dst.mkdir(parents=True, exist_ok=True)
        for item in idb_src.glob("*sahi*"):
            if item.is_dir():
                shutil.copytree(
                    item, idb_dst / item.name, ignore=shutil.ignore_patterns("LOCK", "*.lock")
                )

    marker_path.write_text(f"{src_mtime:.6f}", encoding="utf-8")
    return True


def launch_browser_context(playwright: Any, config: dict[str, Any], headed: bool) -> Any:
    """Launch a persistent Chromium/Chrome context so device trust cookies persist."""
    if "sahi" in str(config.get("url", "")).lower():
        sync_chrome_profile_if_newer(config.get("chrome_source_profile"))
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    channel = config.get("browser_channel")
    headless = False if headed else bool(config.get("headless", True))

    launch_kwargs: dict[str, Any] = {
        "user_data_dir": str(PROFILE_DIR),
        "headless": headless,
        "viewport": {"width": 1440, "height": 900},
    }
    if channel:
        launch_kwargs["channel"] = channel

    try:
        return playwright.chromium.launch_persistent_context(**launch_kwargs)
    except Exception as exc:
        if channel:
            LOGGER.warning(
                "Could not launch browser channel '%s' (%s); falling back to bundled Chromium.",
                channel,
                exc,
            )
            launch_kwargs.pop("channel", None)
            return playwright.chromium.launch_persistent_context(**launch_kwargs)
        raise


def navigate_with_retry(
    page: Any, url: str, retries: int = 6, delay_ms: int = 5000
) -> None:
    """Navigate to URL with retries to tolerate post-wake Wi-Fi/DNS startup delays."""
    last_exc: Optional[Exception] = None
    for attempt in range(1, max(1, retries) + 1):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            return
        except Exception as exc:
            last_exc = exc
            if attempt >= retries:
                break
            LOGGER.warning(
                "Navigation attempt %d/%d to %s failed (%s); retrying in %.1fs...",
                attempt,
                retries,
                url,
                exc,
                delay_ms / 1000.0,
            )
            page.wait_for_timeout(delay_ms)
    if last_exc is not None:
        raise last_exc


def _wait_for_otp(page: Any, selectors: dict[str, Any], wait_seconds: int) -> str:
    """Poll while user completes OTP interactively; return 'logged_in', 'pin', or 'timeout'."""
    LOGGER.info("Waiting up to %ds for manual OTP completion in browser...", wait_seconds)
    deadline = dt.datetime.now() + dt.timedelta(seconds=wait_seconds)
    while dt.datetime.now() < deadline:
        if any_marker_visible(page, selectors["logged_in_markers"], timeout_ms=1000):
            return "logged_in"
        if not any_marker_visible(page, selectors["otp_markers"], timeout_ms=500):
            if find_first_visible(page, selectors["pin_inputs"], timeout_ms=500) is not None:
                return "pin"
        page.wait_for_timeout(1500)
    return "timeout"


def _wait_for_interactive_login(
    page: Any,
    selectors: dict[str, Any],
    pin: Optional[str],
    wait_seconds: int,
) -> bool:
    """Wait for user to finish phone/QR/OTP login in Chrome, auto-filling PIN if it appears."""
    LOGGER.info(
        "Waiting up to %ds for interactive login completion in the Chrome window...",
        wait_seconds,
    )
    deadline = dt.datetime.now() + dt.timedelta(seconds=wait_seconds)
    pin_submitted = False
    while dt.datetime.now() < deadline:
        if any_marker_visible(page, selectors["logged_in_markers"], timeout_ms=1000):
            return True
        if not pin_submitted and pin and not any_marker_visible(page, selectors["otp_markers"], timeout_ms=400):
            if find_first_visible(page, selectors["pin_inputs"], timeout_ms=400) is not None:
                LOGGER.info("PIN screen detected; entering saved PIN.")
                if enter_pin(page, pin, selectors["pin_inputs"]):
                    submit_el = find_first_visible(page, selectors["submit_buttons"], timeout_ms=1000)
                    if submit_el is not None:
                        submit_el.click()
                    pin_submitted = True
                    page.wait_for_timeout(2000)
                    continue
        page.wait_for_timeout(1500)
    return False


def _dismiss_risk_disclosure(page: Any, selectors: dict[str, Any]) -> None:
    """Dismiss SEBI 'Risk disclosure on derivatives' ('I understand') modal if shown."""
    btn = find_first_visible(
        page,
        selectors.get("risk_disclosure_buttons", []),
        timeout_ms=1500,
    )
    if btn is not None:
        LOGGER.info("Dismissing SEBI risk disclosure modal ('I understand').")
        _click_element(btn)
        page.wait_for_timeout(1500)


def _handle_otp_challenge(
    page: Any,
    config: dict[str, Any],
    selectors: dict[str, Any],
    interactive_otp: bool,
) -> str:
    """Resolve an OTP challenge via Telegram bot (if configured) or interactive browser wait."""
    wait_seconds = int(config.get("otp_wait_seconds", 900))
    notify_macos(
        "Sahi P&L Protect: OTP Required",
        "web.sahi.com requested an OTP. Check Telegram or log in manually.",
    )

    tg_token, tg_chat_id = get_telegram_credentials()
    if tg_token and tg_chat_id:
        api_base = str(config.get("telegram_api_base", telegram_bot.TELEGRAM_API_BASE))
        offset = telegram_bot.get_latest_update_offset(tg_token, api_base=api_base)
        mins = max(1, round(wait_seconds / 60))
        telegram_bot.send_telegram_message(
            tg_token,
            tg_chat_id,
            f"🔐 Sahi requested an OTP to log in. Reply here with the OTP (waiting up to {mins} min).",
            api_base=api_base,
        )
        LOGGER.info("Waiting up to %ds for OTP via Telegram bot...", wait_seconds)
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            remaining = max(1, int(deadline - time.monotonic()))
            otp = telegram_bot.poll_for_telegram_otp(
                tg_token,
                tg_chat_id,
                timeout_seconds=remaining,
                initial_offset=offset,
                api_base=api_base,
            )
            if not otp:
                break
            offset = telegram_bot.get_latest_update_offset(tg_token, api_base=api_base)
            LOGGER.info("Received OTP via Telegram; submitting to web.sahi.com.")
            otp_selectors = list(selectors.get("otp_inputs", []))
            if "input[type='text']" not in otp_selectors:
                otp_selectors.append("input[type='text']")
            if not enter_pin(page, otp, otp_selectors):
                telegram_bot.send_telegram_message(
                    tg_token,
                    tg_chat_id,
                    "❌ Could not locate the OTP input box on web.sahi.com.",
                    api_base=api_base,
                )
                return "failed"

            submit_el = find_first_visible(page, selectors["submit_buttons"], timeout_ms=1500)
            if submit_el is not None:
                _click_element(submit_el)
            page.wait_for_timeout(4000)
            _enable_flutter_semantics(page)
            _dismiss_risk_disclosure(page, selectors)

            if any_marker_visible(page, selectors["logged_in_markers"], timeout_ms=2500, wait=True):
                telegram_bot.send_telegram_message(
                    tg_token, tg_chat_id, "✅ Sahi OTP accepted and logged in.", api_base=api_base
                )
                return "logged_in"
            if find_first_visible(page, selectors["pin_inputs"], timeout_ms=1000) is not None:
                telegram_bot.send_telegram_message(
                    tg_token, tg_chat_id, "✅ OTP accepted; entering PIN now...", api_base=api_base
                )
                return "pin"
            telegram_bot.send_telegram_message(
                tg_token,
                tg_chat_id,
                "⚠️ OTP did not complete login yet. Reply with a new OTP if needed.",
                api_base=api_base,
            )

        telegram_bot.send_telegram_message(
            tg_token, tg_chat_id, "⏰ Timed out waiting for Sahi OTP.", api_base=api_base
        )
        return "timeout"

    if not interactive_otp:
        return "failed"
    return _wait_for_otp(page, selectors, wait_seconds)


def _submit_phone_for_otp_if_needed(
    page: Any,
    config: dict[str, Any],
    selectors: dict[str, Any],
    phone: Optional[str],
) -> None:
    """Enter mobile number on login/Get-OTP screen (asking via Telegram if not stored)."""
    get_otp_btn = find_first_visible(page, selectors.get("get_otp_buttons", []), timeout_ms=1000)
    phone_selectors = list(selectors["phone_input"])
    if get_otp_btn is not None and "input[type='text']" not in phone_selectors:
        phone_selectors.append("input[type='text']")

    phone_el = find_first_visible(page, phone_selectors, timeout_ms=1500)
    if phone_el is None:
        return

    resolved_phone = phone
    if not resolved_phone and get_otp_btn is not None:
        tg_token, tg_chat_id = get_telegram_credentials()
        if tg_token and tg_chat_id:
            api_base = str(config.get("telegram_api_base", telegram_bot.TELEGRAM_API_BASE))
            offset = telegram_bot.get_latest_update_offset(tg_token, api_base=api_base)
            telegram_bot.send_telegram_message(
                tg_token,
                tg_chat_id,
                "📱 Sahi needs your mobile number to send an OTP. Reply with your 10-digit number (or save it via --setup).",
                api_base=api_base,
            )
            resolved_phone = telegram_bot.poll_for_telegram_otp(
                tg_token, tg_chat_id, timeout_seconds=300, initial_offset=offset, api_base=api_base
            )

    if not resolved_phone:
        return

    LOGGER.info("Entering registered mobile number.")
    _fill_text_input(page, phone_el, resolved_phone)
    pin_already_visible = find_first_visible(page, selectors["pin_inputs"], timeout_ms=500) is not None
    if not pin_already_visible:
        action_btn = get_otp_btn or find_first_visible(page, selectors["submit_buttons"], timeout_ms=1500)
        if action_btn is not None:
            _click_element(action_btn)
            page.wait_for_timeout(3000)
            _enable_flutter_semantics(page)


def ensure_logged_in(
    page: Any,
    config: dict[str, Any],
    phone: Optional[str],
    pin: Optional[str],
    interactive_otp: bool,
) -> bool:
    """Ensure the session on web.sahi.com is authenticated."""
    selectors = config["selectors"]
    url = config["url"]

    LOGGER.info("Opening %s", url)
    navigate_with_retry(page, url)
    page.wait_for_timeout(3500)
    _enable_flutter_semantics(page)
    _dismiss_risk_disclosure(page, selectors)

    if any_marker_visible(page, selectors["logged_in_markers"], timeout_ms=2500):
        LOGGER.info("Active session already authenticated.")
        return True

    _submit_phone_for_otp_if_needed(page, config, selectors, phone)

    if any_marker_visible(page, selectors["otp_markers"], timeout_ms=1500):
        LOGGER.warning("OTP challenge detected on web.sahi.com.")
        otp_state = _handle_otp_challenge(page, config, selectors, interactive_otp)
        if otp_state == "logged_in":
            LOGGER.info("Login completed after OTP.")
            return True
        if otp_state in ("timeout", "failed"):
            if otp_state == "timeout":
                LOGGER.error("Timed out waiting for OTP completion.")
            return False

    if not any_marker_visible(page, selectors["logged_in_markers"], timeout_ms=1500):
        if find_first_visible(page, selectors["pin_inputs"], timeout_ms=1000) is None:
            if interactive_otp:
                notify_macos(
                    "Sahi P&L Protect: Login Action Needed",
                    "Complete phone/OTP login in the open Chrome window.",
                )
                return _wait_for_interactive_login(
                    page, selectors, pin, int(config.get("otp_wait_seconds", 900))
                )
            LOGGER.error("Could not locate PIN input field(s) on login screen.")
            return False

        if not pin:
            LOGGER.error("No SAHI_PIN found in Keychain or environment. Run --setup first.")
            return False

        LOGGER.info("Entering PIN to unlock Sahi web session.")
        if not enter_pin(page, pin, selectors["pin_inputs"]):
            LOGGER.error("Could not locate PIN input field(s) on login screen.")
            return False

        submit_el = find_first_visible(page, selectors["submit_buttons"], timeout_ms=1500)
        if submit_el is not None:
            _click_element(submit_el)

        page.wait_for_timeout(4000)
        _enable_flutter_semantics(page)
        _dismiss_risk_disclosure(page, selectors)

    if any_marker_visible(page, selectors["otp_markers"], timeout_ms=1500):
        LOGGER.warning("OTP required after PIN submission.")
        otp_state = _handle_otp_challenge(page, config, selectors, interactive_otp)
        if otp_state == "logged_in":
            LOGGER.info("Login completed after post-PIN OTP.")
            return True
        if otp_state == "pin" and pin and enter_pin(page, pin, selectors["pin_inputs"]):
            submit_el = find_first_visible(page, selectors["submit_buttons"], timeout_ms=1500)
            if submit_el is not None:
                _click_element(submit_el)
            page.wait_for_timeout(4000)
            _enable_flutter_semantics(page)
            _dismiss_risk_disclosure(page, selectors)
        else:
            return False

    logged_in = any_marker_visible(page, selectors["logged_in_markers"], timeout_ms=5000, wait=True)
    if logged_in:
        LOGGER.info("Successfully logged into web.sahi.com.")
    else:
        LOGGER.error("Login did not reach authenticated workspace.")
    return logged_in


def extract_account_value(
    page: Any, config: dict[str, Any], recorder: NetworkRecorder
) -> Optional[float]:
    """Read total account value from intercepted API data or the Funds UI."""
    selectors = config["selectors"]

    funds_nav = find_first_visible(page, selectors["funds_nav"], timeout_ms=2500)
    if funds_nav is not None:
        _click_element(funds_nav)
        page.wait_for_timeout(2500)

    resolved: Optional[float] = None
    if recorder.captured_value is not None:
        resolved = recorder.captured_value

    if resolved is None:
        el = find_first_visible(page, selectors["account_value_selectors"], timeout_ms=2500, wait=True)
        if el is not None:
            val = parse_inr_amount(el.inner_text())
            if val is not None and val > 0:
                resolved = val

    if resolved is None:
        for label in selectors["account_value_labels"]:
            try:
                label_group = page.get_by_text(label, exact=False)
                count = label_group.count()
                for idx in range(min(count, 10)):
                    label_loc = label_group.nth(idx)
                    if not label_loc.is_visible():
                        continue
                    container_text = label_loc.locator("xpath=..").inner_text()
                    val = parse_inr_amount(container_text)
                    if val is not None and val > 0:
                        resolved = val
                        break
                    parent_text = label_loc.locator("xpath=../..").inner_text()
                    val = parse_inr_amount(parent_text)
                    if val is not None and val > 0:
                        resolved = val
                        break
                if resolved is not None:
                    break
            except Exception:
                continue

    close_btn = find_first_visible(page, selectors.get("modal_close_button", []), timeout_ms=800)
    if close_btn is not None:
        _click_element(close_btn)
        page.wait_for_timeout(800)

    if resolved is not None:
        return resolved
    return recorder.limits_rupees


def _find_in_modal_or_page(
    page: Any,
    selectors: list[str],
    timeout_ms: int = 1500,
    wait: bool = False,
) -> Any:
    """Search inside an active dialog/modal first when present, falling back to page."""
    modal_selectors = ["[role='dialog']", "[aria-modal='true']"]
    modal_scope = _find_visible_now(page, modal_selectors)
    if modal_scope is not None:
        scoped = find_first_visible(page, selectors, timeout_ms=timeout_ms, wait=wait, scope=modal_scope)
        if scoped is not None:
            return scoped
    return find_first_visible(page, selectors, timeout_ms=timeout_ms, wait=wait)


def _is_toggle_checked(toggle: Any) -> Optional[bool]:
    """Return True/False if toggle state can be determined, else None."""
    try:
        return bool(toggle.is_checked())
    except Exception:
        pass
    try:
        aria = toggle.get_attribute("aria-checked")
        if aria in ("true", "false"):
            return aria == "true"
    except Exception:
        pass
    try:
        nested_cb = toggle.locator("input[type='checkbox']").first
        if nested_cb is not None and nested_cb.is_visible():
            return bool(nested_cb.is_checked())
    except Exception:
        pass
    return None


def _fill_text_input(page: Any, element: Any, value: str) -> None:
    """Fill an input reliably, clearing existing Flutter Web controller text first."""
    element.click()
    is_flutter_app = False
    try:
        is_flutter_app = bool(
            page.evaluate("() => document.querySelector('flt-glass-pane') !== null")
        )
    except Exception:
        is_flutter_app = False

    if is_flutter_app and hasattr(page, "keyboard"):
        page.wait_for_timeout(150)
        select_all = "Meta+a" if sys.platform == "darwin" else "Control+a"
        page.keyboard.press(select_all)
        page.keyboard.press("Backspace")
        page.wait_for_timeout(100)
        element.type(value, delay=30)
        page.wait_for_timeout(300)
        return

    element.fill(value)


def _accept_disclaimer_if_present(page: Any, selectors: dict[str, Any], timeout_ms: int = 1200) -> bool:
    """Accept a P&L Protect disclaimer dialog if visible."""
    accept_btn = _find_in_modal_or_page(
        page, selectors["disclaimer_accept_button"], timeout_ms=timeout_ms, wait=True
    )
    if accept_btn is None:
        return False
    checkbox = _find_in_modal_or_page(page, selectors["disclaimer_checkbox"], timeout_ms=600)
    if checkbox is not None:
        try:
            if not checkbox.is_checked():
                checkbox.check()
        except Exception:
            _click_element(checkbox)
    _click_element(accept_btn)
    page.wait_for_timeout(1500)
    return True


def apply_pnl_protect(
    page: Any,
    config: dict[str, Any],
    stop_amount: int,
    target_amount: Optional[int],
    dry_run: bool,
) -> bool:
    """Navigate to P&L Protect and configure daily risk limits."""
    selectors = config["selectors"]

    pos_nav = find_first_visible(page, selectors["positions_nav"], timeout_ms=2500)
    if pos_nav is not None:
        _click_element(pos_nav)
        page.wait_for_timeout(1500)

    open_btn = find_first_visible(page, selectors["open_pnl_protect_button"], timeout_ms=4000, wait=True)
    if open_btn is None:
        LOGGER.error("Could not find 'P&L Protect' button on the page.")
        return False

    _click_element(open_btn)
    page.wait_for_timeout(1500)

    _accept_disclaimer_if_present(page, selectors, timeout_ms=800)

    stop_switch = _find_in_modal_or_page(page, selectors.get("pnl_stop_switch", []), timeout_ms=1000)
    if stop_switch is not None and _is_toggle_checked(stop_switch) is False:
        _click_element(stop_switch)
        page.wait_for_timeout(600)

    stop_input = _find_in_modal_or_page(page, selectors["pnl_stop_input"], timeout_ms=3500, wait=True)
    if stop_input is None:
        LOGGER.error("Could not find P&L Stop input field inside P&L Protect modal.")
        return False

    stop_value = f"-{stop_amount}" if config.get("pnl_stop_negative", True) else str(stop_amount)
    _fill_text_input(page, stop_input, stop_value)
    LOGGER.info("Entered P&L Stop amount: %s (input=%s)", format_inr(stop_amount), stop_value)

    if target_amount is not None:
        target_switch = _find_in_modal_or_page(page, selectors.get("pnl_target_switch", []), timeout_ms=1000)
        if target_switch is not None and _is_toggle_checked(target_switch) is False:
            _click_element(target_switch)
            page.wait_for_timeout(600)
        target_input = _find_in_modal_or_page(page, selectors["profit_target_input"], timeout_ms=1500)
        if target_input is not None:
            _fill_text_input(page, target_input, str(target_amount))
            LOGGER.info("Entered Profit Target amount: %s", format_inr(target_amount))
        else:
            LOGGER.warning("Profit target configured, but input field was not found.")

    if config.get("enable_kill_switch", False):
        ks_toggle = _find_in_modal_or_page(page, selectors["kill_switch_toggle"], timeout_ms=1000)
        if ks_toggle is not None:
            state = _is_toggle_checked(ks_toggle)
            if state is True:
                LOGGER.info("Kill Switch toggle is already enabled.")
            else:
                _click_element(ks_toggle)
                LOGGER.info("Enabled Kill Switch toggle.")

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(LOG_DIR / "pnl_protect_filled.png"))

    if dry_run:
        LOGGER.info("[DRY RUN] Skipping final Save/Confirm click. Screenshot saved to logs/pnl_protect_filled.png.")
        return True

    save_btn = _find_in_modal_or_page(page, selectors["save_pnl_protect_button"], timeout_ms=2500, wait=True)
    if save_btn is None:
        LOGGER.error("Could not locate Save/Confirm button for P&L Protect.")
        return False

    _click_element(save_btn)
    page.wait_for_timeout(1500)
    for _ in range(3):
        if not _accept_disclaimer_if_present(page, selectors, timeout_ms=2000):
            break
        LOGGER.info("Accepted post-submit P&L Protect confirmation/disclaimer dialog.")
        page.wait_for_timeout(1200)

    page.screenshot(path=str(LOG_DIR / "pnl_protect_saved.png"))
    LOGGER.info("Submitted P&L Protect configuration.")
    return True


def dump_inspect_diagnostics(page: Any, recorder: NetworkRecorder) -> None:
    """Write visible DOM controls and captured JSON responses to logs/inspect_dump.json."""
    inputs = page.evaluate(
        """() => Array.from(document.querySelectorAll('input, button, a, [role="button"], [role="tab"]')).slice(0, 150).map(el => ({
            tag: el.tagName,
            type: el.getAttribute('type'),
            name: el.getAttribute('name'),
            id: el.getAttribute('id'),
            placeholder: el.getAttribute('placeholder'),
            ariaLabel: el.getAttribute('aria-label'),
            dataTestId: el.getAttribute('data-testid'),
            inputMode: el.getAttribute('inputmode'),
            maxLength: el.getAttribute('maxlength'),
            text: (el.innerText || '').trim().slice(0, 80)
        }))"""
    )
    body_text = page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 2000)")
    dump = {
        "url": page.url,
        "title": page.title(),
        "body_text_sample": body_text,
        "elements": inputs,
        "api_snapshots": recorder.api_snapshots[-25:],
    }
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(LOG_DIR / "inspect_page.png"))
    out_path = LOG_DIR / "inspect_dump.json"
    with out_path.open("w", encoding="utf-8") as handle:
        json.dump(dump, handle, indent=2)
    LOGGER.info("Wrote DOM & API diagnostic snapshot to %s", out_path)


def run_setup_telegram(config: dict[str, Any]) -> int:
    """Save Telegram bot token and auto-discover chat_id into macOS Keychain."""
    print("\n=== Telegram OTP Bot Setup ===")
    print("1. Open @BotFather in Telegram -> send /newbot -> copy the bot token.")
    print("2. Open your new bot in Telegram so it is ready to receive /start.\n")

    existing_token, existing_chat = get_telegram_credentials()
    entered_token = getpass.getpass(
        "Paste Telegram Bot Token (hidden, Enter to keep existing): "
    ).strip()
    token = entered_token or existing_token or ""
    if not token:
        print("No Telegram bot token provided; aborting.")
        return EXIT_ERROR

    save_keychain_secret(KEYCHAIN_TG_TOKEN_ACCOUNT, token)
    print("Saved Telegram bot token in macOS Keychain.")

    api_base = str(config.get("telegram_api_base", telegram_bot.TELEGRAM_API_BASE))
    print("\nNow open your bot in Telegram and tap Start (or send 'hi') within 120s...")
    found = telegram_bot.discover_chat_id(token, wait_seconds=120, api_base=api_base)
    if found is None:
        if existing_chat:
            print(f"No new message seen; keeping existing chat_id ({existing_chat}).")
            return EXIT_OK
        print("Timed out waiting for your /start message in Telegram.")
        return EXIT_ERROR

    chat_id, label = found
    save_keychain_secret(KEYCHAIN_TG_CHAT_ACCOUNT, chat_id)
    telegram_bot.send_telegram_message(
        token,
        chat_id,
        "✅ Sahi P&L Protect Telegram OTP bot connected! You will receive OTP prompts and daily P&L Protect status here.",
        api_base=api_base,
    )
    print(f"Connected Telegram chat for '{label}' (chat_id={chat_id}) and saved in macOS Keychain.")
    return EXIT_OK


def _wait_for_apply_window(
    page: Any,
    config: dict[str, Any],
    recorder: NetworkRecorder,
    apply_at: str,
    phone: Optional[str],
    pin: Optional[str],
    interactive_otp: bool,
) -> bool:
    """Keep Playwright session alive until apply_at (e.g. 09:15:05), then refresh before P&L Protect."""
    wait_s = compute_wait_until_seconds(apply_at, max_wait_seconds=1200)
    if wait_s <= 0:
        return True

    LOGGER.info(
        "Login succeeded early. Waiting %.1fs until %s (market open) before setting P&L Protect...",
        wait_s,
        apply_at,
    )
    notify_telegram(
        config,
        f"✅ Sahi logged in. Holding session until {apply_at} to set 1% P&L Protect.",
    )
    remaining = wait_s
    while remaining > 0:
        chunk_ms = int(min(15.0, remaining) * 1000)
        page.wait_for_timeout(max(500, chunk_ms))
        remaining = compute_wait_until_seconds(apply_at, max_wait_seconds=1200)

    recorder.captured_value = None
    recorder.captured_priority = None
    recorder.limits_rupees = None
    return ensure_logged_in(page, config, phone, pin, interactive_otp=interactive_otp)


def run_setup(config: dict[str, Any]) -> int:
    """Interactively save credentials in macOS Keychain and warm up the browser session."""
    print("\n=== Sahi P&L Protect Initial Setup ===")
    existing_phone, existing_pin = get_credentials()
    phone = existing_phone or ""
    pin = existing_pin or ""

    if sys.stdin.isatty():
        entered_phone = input(
            "Enter Sahi registered mobile number (optional, press Enter to skip): "
        ).strip()
        entered_pin = getpass.getpass("Enter Sahi login PIN (hidden, Enter to keep existing): ").strip()
        if entered_phone:
            phone = entered_phone
            save_keychain_secret(KEYCHAIN_PHONE_ACCOUNT, phone)
            print("Saved mobile number in macOS Keychain.")
        if entered_pin:
            pin = entered_pin
            save_keychain_secret(KEYCHAIN_PIN_ACCOUNT, pin)
            print("Saved PIN in macOS Keychain.")
        elif not pin:
            print("No PIN entered; skipping Keychain PIN update.")
    else:
        if pin:
            print("Using PIN already stored in macOS Keychain / environment.")
        else:
            print("Non-interactive terminal and no PIN stored in Keychain.")

    print("\nOpening Google Chrome / Chromium so you can complete initial login (including OTP if prompted)...")
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        context = launch_browser_context(p, config, headed=True)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            ok = ensure_logged_in(page, config, phone or None, pin or None, interactive_otp=True)
            if ok:
                print("\nSession authenticated and persisted in:", PROFILE_DIR)
                print("Next step: run `.venv/bin/python sahi_pnl_protect.py --dry-run --headed --force`")
                return EXIT_OK
            print("\nLogin did not complete. Re-run `--setup` and finish OTP in the browser window.")
            return EXIT_ERROR
        finally:
            context.close()


def compute_wait_until_seconds(
    target_hms: str,
    now: Optional[dt.datetime] = None,
    max_wait_seconds: int = 180,
) -> float:
    """Return seconds to sleep before target HH:MM[:SS] if within max_wait_seconds."""
    parts = [int(part) for part in target_hms.strip().split(":")]
    if len(parts) == 2:
        hour, minute, second = parts[0], parts[1], 0
    elif len(parts) == 3:
        hour, minute, second = parts
    else:
        raise ValueError(f"Expected HH:MM or HH:MM:SS, got {target_hms!r}")

    current = now or dt.datetime.now()
    target = current.replace(hour=hour, minute=minute, second=second, microsecond=0)
    delta = (target - current).total_seconds()
    if 0 < delta <= max_wait_seconds:
        return delta
    return 0.0


def run_automation(args: argparse.Namespace, config: dict[str, Any]) -> int:
    """Execute the daily login, account value check, and P&L Protect setup."""
    should_run, reason = is_trading_day(None, config, force=args.force)
    if not should_run:
        LOGGER.info("Skipping run: %s", reason)
        return EXIT_OK

    if getattr(args, "wait_until", None):
        wait_s = compute_wait_until_seconds(args.wait_until)
        if wait_s > 0:
            LOGGER.info("Pre-market wake buffer: waiting %.1fs until %s...", wait_s, args.wait_until)
            time.sleep(wait_s)

    phone, pin = get_credentials()
    if not pin and not args.inspect:
        LOGGER.error("Missing Sahi PIN. Run `python3 sahi_pnl_protect.py --setup` first.")
        notify_macos("Sahi P&L Protect Error", "Missing PIN in Keychain. Run --setup.")
        notify_telegram(config, "❌ Sahi P&L Protect Error: Missing PIN in Keychain. Run --setup.")
        return EXIT_ERROR

    from playwright.sync_api import sync_playwright

    recorder = NetworkRecorder(
        target_keys=config.get("api_account_value_keys", []),
        inspect_mode=args.inspect,
    )

    with sync_playwright() as p:
        context = launch_browser_context(p, config, headed=args.headed or args.inspect)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.on("response", recorder.handle_response)

            if args.inspect:
                LOGGER.info("Inspect mode active. Navigating to %s and capturing DOM + API JSON...", config["url"])
                navigate_with_retry(page, config["url"])
                page.wait_for_timeout(4000)
                dump_inspect_diagnostics(page, recorder)
                return EXIT_OK

            if not ensure_logged_in(page, config, phone, pin, interactive_otp=args.headed):
                LOG_DIR.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(LOG_DIR / "login_failed.png"))
                if any_marker_visible(page, config["selectors"]["otp_markers"], timeout_ms=500):
                    return EXIT_OTP_REQUIRED
                notify_macos("Sahi P&L Protect Error", "Login failed. Check logs/login_failed.png.")
                notify_telegram(config, "❌ Sahi login failed. Check logs/login_failed.png.")
                return EXIT_ERROR

            if getattr(args, "apply_at", None):
                if not _wait_for_apply_window(
                    page,
                    config,
                    recorder,
                    args.apply_at,
                    phone,
                    pin,
                    interactive_otp=args.headed,
                ):
                    LOG_DIR.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(LOG_DIR / "login_failed.png"))
                    notify_macos("Sahi P&L Protect Error", "Session expired before 9:15 AM.")
                    notify_telegram(config, "❌ Sahi session expired before 9:15 AM.")
                    return EXIT_ERROR

            account_value = extract_account_value(page, config, recorder)
            if account_value is None:
                LOG_DIR.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(LOG_DIR / "account_value_error.png"))
                LOGGER.error("Failed to determine account value. Run with --inspect to check selectors/API.")
                notify_macos("Sahi P&L Protect Error", "Could not read account value. Check logs.")
                notify_telegram(config, "❌ Could not read Sahi account value at 9:15 AM.")
                return EXIT_ERROR

            min_val = float(config.get("min_account_value", 0.0))
            if account_value < min_val:
                LOGGER.error("Account value %.2f is below min_account_value %.2f; aborting.", account_value, min_val)
                msg = f"Account value {format_inr(account_value)} is below minimum {format_inr(min_val)}."
                notify_macos("Sahi P&L Protect Aborted", msg)
                notify_telegram(config, f"⚠️ Sahi P&L Protect aborted: {msg}")
                return EXIT_ERROR

            risk_pct = float(config.get("risk_percent", 1.0))
            target_pct = config.get("profit_target_percent")
            stop_amount, target_amount = compute_pnl_protect_limits(
                account_value,
                risk_percent=risk_pct,
                profit_target_percent=float(target_pct) if target_pct is not None else None,
            )

            LOGGER.info(
                "Account value: %s | %g%% P&L Stop: -%s",
                format_inr(account_value),
                risk_pct,
                format_inr(stop_amount),
            )

            if not apply_pnl_protect(page, config, stop_amount, target_amount, dry_run=args.dry_run):
                LOG_DIR.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(LOG_DIR / "pnl_protect_error.png"))
                notify_macos("Sahi P&L Protect Error", "Failed to apply P&L Protect. Check logs.")
                notify_telegram(config, "❌ Failed to apply Sahi P&L Protect. Check logs/pnl_protect_error.png.")
                return EXIT_ERROR

            status_prefix = "[DRY RUN] " if args.dry_run else ""
            summary = f"Stop set to -{format_inr(stop_amount)} ({risk_pct:g}% of {format_inr(account_value)})"
            notify_macos(f"{status_prefix}Sahi P&L Protect Active", summary)
            notify_telegram(config, f"✅ {status_prefix}Sahi P&L Protect Active: {summary}")
            return EXIT_OK
        except Exception as exc:
            LOGGER.exception("Unhandled error during Sahi P&L Protect run: %s", exc)
            notify_macos("Sahi P&L Protect Failed", str(exc)[:120])
            notify_telegram(config, f"❌ Sahi P&L Protect failed: {str(exc)[:300]}")
            return EXIT_ERROR
        finally:
            context.close()


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Log into web.sahi.com and set daily P&L Protect to 1% of account value."
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Path to config.json")
    parser.add_argument("--setup", action="store_true", help="Save PIN in macOS Keychain and authenticate once")
    parser.add_argument(
        "--setup-telegram",
        action="store_true",
        help="Configure Telegram bot token & chat ID in macOS Keychain for remote OTP",
    )
    parser.add_argument("--dry-run", action="store_true", help="Compute and fill values without clicking Save")
    parser.add_argument("--inspect", action="store_true", help="Dump visible DOM elements and Sahi API JSON keys")
    parser.add_argument("--headed", action="store_true", help="Show the browser window during execution")
    parser.add_argument("--force", action="store_true", help="Run even on weekends or configured NSE holidays")
    parser.add_argument(
        "--wait-until",
        default=None,
        help="Wait up to 180s until local HH:MM[:SS] (e.g. 09:00:05) after wake before login",
    )
    parser.add_argument(
        "--apply-at",
        default=None,
        help="After login, hold session until local HH:MM[:SS] (e.g. 09:15:05) before setting P&L Protect",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=0,
        help="Number of retry attempts after a failed run (skipped on OTP required)",
    )
    parser.add_argument(
        "--retry-delay-seconds",
        type=int,
        default=15,
        help="Seconds to wait between retries (default: 15)",
    )
    parser.add_argument("--test-notify", action="store_true", help="Send a test macOS desktop notification and exit")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging")
    return parser.parse_args(argv)


def run_with_retries(args: argparse.Namespace, config: dict[str, Any]) -> int:
    """Run automation with bounded retries on non-OTP errors (ensuring retry is after 09:15:10 if scheduled)."""
    retries = max(0, int(getattr(args, "retries", 0)))
    delay_s = max(1, int(getattr(args, "retry_delay_seconds", 15)))
    last_code = EXIT_ERROR

    for attempt in range(1, retries + 2):
        last_code = run_automation(args, config)
        if last_code == EXIT_OK or last_code == EXIT_OTP_REQUIRED:
            return last_code
        if attempt > retries:
            break

        wait_s = float(delay_s)
        if getattr(args, "wait_until", None):
            wait_s = max(wait_s, compute_wait_until_seconds("09:15:10", max_wait_seconds=180))
        if config.get("chrome_source_profile") and "sahi" in str(config.get("url", "")).lower():
            sync_chrome_profile_if_newer(config.get("chrome_source_profile"), force=True)
        LOGGER.warning(
            "Attempt %d/%d failed (exit=%d); retrying in %.1fs...",
            attempt,
            retries + 1,
            last_code,
            wait_s,
        )
        time.sleep(wait_s)

    return last_code


def main(argv: Optional[list[str]] = None) -> int:
    """Entry point."""
    args = parse_args(argv)
    setup_logging(verbose=args.verbose)

    if args.test_notify:
        notify_macos("Sahi P&L Protect", "Test notification succeeded.")
        return EXIT_OK

    try:
        config = load_config(args.config)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        LOGGER.error("Failed to load config (%s): %s", args.config, exc)
        notify_macos("Sahi P&L Protect Config Error", str(exc)[:120])
        notify_telegram({}, f"❌ Sahi P&L Protect config error ({args.config}): {str(exc)[:200]}")
        return EXIT_ERROR

    if args.setup_telegram:
        return run_setup_telegram(config)
    if args.setup:
        return run_setup(config)
    return run_with_retries(args, config)


if __name__ == "__main__":
    sys.exit(main())
