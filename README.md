# Sahi P&L Protect Automation

Automates daily login to [`web.sahi.com`](https://web.sahi.com) using your PIN, reads your current account value from Sahi, calculates 1% of account value (rounded to the nearest ₹1), and sets **P&L Protect** daily at **9:15 AM** on macOS—even if your Mac is asleep.

## Files

- `sahi_pnl_protect.py` — Main automation CLI (Keychain credentials, persistent Chrome session, PIN login, Funds extraction, P&L Protect configuration, macOS notifications, `--inspect` diagnostics).
- `config.example.json` — Default configuration, 2026 NSE holidays, CSS/text selectors, and API JSON keys.
- `com.sahi.pnlprotect.plist.template` — `launchd` LaunchAgent template (`StartCalendarInterval` at `09:15`, wrapped with `caffeinate -i -s -u`).
- `install_schedule.sh` — Installs the LaunchAgent and configures `pmset` wake-from-sleep at `09:14:30 AM` Mon–Fri.
- `uninstall_schedule.sh` — Unloads/removes the LaunchAgent and cancels the `pmset` wake schedule.
- `tests/` — Unit tests and real headless-Chrome Playwright end-to-end tests against a local mock server.

## 1. Install Dependencies

```bash
cd /Users/nileshtiwari/.gemini/antigravity/scratch/sahi-pnl-protect
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

This uses your installed Google Chrome (`"browser_channel": "chrome"` in config) and falls back to Playwright's Chromium if needed (if using bundled Chromium instead of Chrome, run `.venv/bin/playwright install chromium`).

## 2. Optional Configuration

Copy `config.example.json` to `config.json` if you want to customize settings (e.g., `risk_percent`, `profit_target_percent`, `enable_kill_switch`, `nse_holidays`, or selectors). Any omitted keys automatically fall back to `config.example.json`.

## 3. One-Time Setup & Verification

1. Save your Sahi PIN (and optional mobile number) to **macOS Keychain** and warm up the persistent browser profile (`.browser-profile/`):

   ```bash
   .venv/bin/python sahi_pnl_protect.py --setup
   ```

   If `web.sahi.com` asks for a rare initial OTP, complete it in the opened Chrome window so the trusted device session is saved.

2. Test a dry run with the browser visible (computes 1% and fills P&L Protect **without** clicking Save):

   ```bash
   .venv/bin/python sahi_pnl_protect.py --dry-run --headed --force
   ```

3. If any selector or account value key needs adjustment for your Sahi account layout, dump DOM elements and Sahi API JSON keys to `logs/inspect_dump.json`:

   ```bash
   .venv/bin/python sahi_pnl_protect.py --inspect --force
   ```

4. Verify macOS notifications work:

   ```bash
   .venv/bin/python sahi_pnl_protect.py --test-notify
   ```

## 4. Enable Daily 9:15 AM Schedule (Including Sleep Wake)

Run the installer **without** `sudo` (it will prompt for `sudo` only when configuring `pmset`):

```bash
./install_schedule.sh
```

What this configures:
- **Wake from sleep**: `sudo pmset repeat wakeorpoweron MTWRF 09:14:30` wakes the Mac 30 seconds before market open on weekdays (safely inside macOS's 1-minute idle sleep window) so Wi-Fi and DNS settle before 9:15 AM. `sahi_pnl_protect.py` also retries initial page navigation (up to 6 attempts) if Wi-Fi takes a few extra seconds after wake.
- **LaunchAgent**: `~/Library/LaunchAgents/com.sahi.pnlprotect.plist` triggers at `09:15` daily, wrapped with `/usr/bin/caffeinate -i -s -u` so macOS does not go back to sleep mid-run.
- **Non-trading days**: Weekends and dates in `nse_holidays` are skipped automatically (exit code `0`).

### Important macOS Notes

- **Stay logged in**: Screen locked or Mac asleep works; completely logged out or shut down without auto-login prevents `LaunchAgents` and `login.keychain-db` access.
- **Clamshell mode**: On MacBooks with the lid closed and no power/external display connected, macOS may restrict full wake. Keep the Mac plugged into power (or lid open) if waking from deep sleep.
- **Rare OTP prompts**: If Sahi unexpectedly demands an OTP during an unattended 9:15 AM run, the script sends a macOS notification (`Sahi P&L Protect: OTP Required`), saves `logs/login_failed.png`, and exits with code `2`. Run `--setup` to refresh the trusted session.
- **Credentials via environment (optional)**: `SAHI_PIN` and `SAHI_PHONE` environment variables override Keychain values if set.

## 5. Check Status & Logs

```bash
launchctl list | grep sahi
pmset -g sched
tail -n 50 logs/sahi_protect.log
```

## 6. Uninstall Schedule

```bash
./uninstall_schedule.sh
```

Pass `--no-wake` to either `install_schedule.sh` or `uninstall_schedule.sh` to skip modifying `pmset`.

## 7. Run Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```
