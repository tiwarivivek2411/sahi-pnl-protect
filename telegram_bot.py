"""Telegram Bot API helpers for remote Sahi OTP prompt & notifications."""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional

LOGGER = logging.getLogger("sahi_pnl_protect")

TELEGRAM_API_BASE = "https://api.telegram.org"


def telegram_api_call(
    token: str,
    method: str,
    payload: Optional[dict[str, Any]] = None,
    timeout: int = 35,
    api_base: str = TELEGRAM_API_BASE,
) -> dict[str, Any]:
    """Call a Telegram Bot API method and return parsed JSON response."""
    base = api_base.rstrip("/")
    url = f"{base}/bot{token}/{method}"
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict) or not parsed.get("ok"):
        desc = parsed.get("description", "unknown error") if isinstance(parsed, dict) else str(parsed)
        raise RuntimeError(f"Telegram API '{method}' failed: {desc}")
    return parsed


def send_telegram_message(
    token: str,
    chat_id: str,
    text: str,
    api_base: str = TELEGRAM_API_BASE,
) -> bool:
    """Send a message to the configured Telegram chat; return True on success."""
    if not token or not chat_id:
        return False
    try:
        telegram_api_call(
            token,
            "sendMessage",
            payload={"chat_id": str(chat_id), "text": text},
            timeout=15,
            api_base=api_base,
        )
        return True
    except Exception as exc:
        LOGGER.warning("Failed to send Telegram message: %s", exc)
        return False


def get_latest_update_offset(token: str, api_base: str = TELEGRAM_API_BASE) -> int:
    """Return update_id + 1 past any already-queued Telegram messages."""
    try:
        resp = telegram_api_call(
            token,
            "getUpdates",
            payload={"timeout": 0, "limit": 100},
            timeout=15,
            api_base=api_base,
        )
        updates = resp.get("result", [])
        if updates:
            return int(updates[-1]["update_id"]) + 1
    except Exception as exc:
        LOGGER.warning("Could not fetch initial Telegram update offset: %s", exc)
    return 0


def extract_otp_code(text: str) -> Optional[str]:
    """Extract a 4-to-8 digit OTP code from a Telegram message."""
    if not text:
        return None
    cleaned = text.strip()
    if re.fullmatch(r"\d{4,8}", cleaned):
        return cleaned
    match = re.search(r"\b(\d{4,8})\b", cleaned)
    return match.group(1) if match else None


def poll_for_telegram_otp(
    token: str,
    chat_id: str,
    *,
    timeout_seconds: int = 900,
    initial_offset: int = 0,
    poll_interval_seconds: int = 20,
    api_base: str = TELEGRAM_API_BASE,
    should_stop: Optional[Callable[[], bool]] = None,
) -> Optional[str]:
    """Long-poll Telegram getUpdates for an OTP reply from the authorized chat_id."""
    target_chat = str(chat_id).strip()
    offset = initial_offset
    deadline = time.monotonic() + max(1, timeout_seconds)

    while time.monotonic() < deadline:
        if should_stop is not None and should_stop():
            return None

        remaining = max(1, int(deadline - time.monotonic()))
        long_poll = min(poll_interval_seconds, remaining)
        try:
            resp = telegram_api_call(
                token,
                "getUpdates",
                payload={"offset": offset, "timeout": long_poll, "allowed_updates": ["message"]},
                timeout=long_poll + 10,
                api_base=api_base,
            )
        except Exception as exc:
            LOGGER.warning("Telegram getUpdates error: %s", exc)
            time.sleep(min(3, remaining))
            continue

        for update in resp.get("result", []):
            update_id = int(update.get("update_id", 0))
            offset = max(offset, update_id + 1)

            msg = update.get("message") or {}
            msg_chat_id = str((msg.get("chat") or {}).get("id", "")).strip()
            if msg_chat_id != target_chat:
                continue

            text = str(msg.get("text") or "")
            otp = extract_otp_code(text)
            if otp:
                return otp

            send_telegram_message(
                token,
                target_chat,
                "Could not find a 4-8 digit OTP in your reply. Please send just the numeric OTP.",
                api_base=api_base,
            )

    return None


def discover_chat_id(
    token: str,
    *,
    wait_seconds: int = 120,
    api_base: str = TELEGRAM_API_BASE,
) -> Optional[tuple[str, str]]:
    """Wait for the user to send /start or any message to the bot and return (chat_id, label)."""
    offset = get_latest_update_offset(token, api_base=api_base)
    deadline = time.monotonic() + max(5, wait_seconds)

    while time.monotonic() < deadline:
        remaining = max(1, int(deadline - time.monotonic()))
        long_poll = min(15, remaining)
        try:
            resp = telegram_api_call(
                token,
                "getUpdates",
                payload={"offset": offset, "timeout": long_poll, "allowed_updates": ["message"]},
                timeout=long_poll + 10,
                api_base=api_base,
            )
        except Exception as exc:
            LOGGER.warning("Waiting for Telegram /start message failed: %s", exc)
            time.sleep(2)
            continue

        for update in resp.get("result", []):
            offset = max(offset, int(update.get("update_id", 0)) + 1)
            msg = update.get("message") or {}
            chat = msg.get("chat") or {}
            chat_id = str(chat.get("id", "")).strip()
            if chat_id:
                label = str(chat.get("username") or chat.get("first_name") or chat_id)
                return chat_id, label

    return None
