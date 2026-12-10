#!/usr/bin/env bash
set -euo pipefail

LABEL="com.sahi.pnlprotect"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TEMPLATE_PATH="${SCRIPT_DIR}/com.sahi.pnlprotect.plist.template"
TARGET_DIR="${HOME}/Library/LaunchAgents"
PLIST_PATH="${TARGET_DIR}/${LABEL}.plist"
LOG_DIR="${SCRIPT_DIR}/logs"
SCRIPT_PATH="${SCRIPT_DIR}/sahi_pnl_protect.py"

SKIP_WAKE=0
DRY_RUN=0

usage() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Install the daily 9:15 AM LaunchAgent for Sahi P&L Protect and configure
macOS wake-from-sleep at 9:14:30 AM (Mon-Fri) via pmset.

Options:
  --no-wake    Install LaunchAgent only; skip 'sudo pmset repeat wakeorpoweron'
  --dry-run    Render and validate plist without installing or changing pmset
  -h, --help   Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --no-wake)
            SKIP_WAKE=1
            shift
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            usage >&2
            exit 1
            ;;
    esac
done

if [[ "$(uname -s)" != "Darwin" ]]; then
    echo "Error: install_schedule.sh is for macOS only." >&2
    exit 1
fi

if [[ "${EUID}" -eq 0 ]]; then
    echo "Error: Do not run this script with sudo." >&2
    echo "Run it as your normal user; it will prompt for sudo only for pmset." >&2
    exit 1
fi

if [[ ! -f "${TEMPLATE_PATH}" ]]; then
    echo "Error: Missing plist template at ${TEMPLATE_PATH}" >&2
    exit 1
fi

if [[ ! -f "${SCRIPT_PATH}" ]]; then
    echo "Error: Missing script at ${SCRIPT_PATH}" >&2
    exit 1
fi

if [[ -x "${SCRIPT_DIR}/.venv/bin/python3" ]]; then
    PYTHON_BIN="${SCRIPT_DIR}/.venv/bin/python3"
elif command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v python3)"
else
    echo "Error: python3 not found. Create .venv or install Python 3." >&2
    exit 1
fi

if ! "${PYTHON_BIN}" -c "import playwright" >/dev/null 2>&1; then
    echo "Error: 'playwright' is not installed for ${PYTHON_BIN}." >&2
    echo "Run: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2
    exit 1
fi

render_plist() {
    local dest="$1"
    "${PYTHON_BIN}" - "${TEMPLATE_PATH}" "${dest}" "${PYTHON_BIN}" "${SCRIPT_PATH}" "${SCRIPT_DIR}" "${LOG_DIR}" <<'PY'
import sys
from pathlib import Path
from xml.sax.saxutils import escape

template_path, dest_path, py_bin, script_path, work_dir, log_dir = sys.argv[1:]
content = Path(template_path).read_text(encoding="utf-8")
replacements = {
    "__PYTHON_BIN__": escape(py_bin),
    "__SCRIPT_PATH__": escape(script_path),
    "__WORK_DIR__": escape(work_dir),
    "__LOG_DIR__": escape(log_dir),
}
for placeholder, value in replacements.items():
    content = content.replace(placeholder, value)
Path(dest_path).write_text(content, encoding="utf-8")
PY
}

if [[ "${DRY_RUN}" -eq 1 ]]; then
    TMP_PLIST="$(mktemp /tmp/com.sahi.pnlprotect.XXXXXX.plist)"
    trap 'rm -f "${TMP_PLIST}"' EXIT
    render_plist "${TMP_PLIST}"
    plutil -lint "${TMP_PLIST}"
    echo "--- Rendered plist preview ---"
    cat "${TMP_PLIST}"
    exit 0
fi

mkdir -p "${TARGET_DIR}" "${LOG_DIR}"
render_plist "${PLIST_PATH}"
plutil -lint "${PLIST_PATH}"

USER_DOMAIN="gui/$(id -u)"
launchctl bootout "${USER_DOMAIN}/${LABEL}" >/dev/null 2>&1 || \
    launchctl unload -w "${PLIST_PATH}" >/dev/null 2>&1 || true

if ! launchctl bootstrap "${USER_DOMAIN}" "${PLIST_PATH}" 2>/dev/null; then
    launchctl load -w "${PLIST_PATH}"
fi

echo "Installed and loaded LaunchAgent: ${PLIST_PATH}"
echo "Using Python: ${PYTHON_BIN}"
echo "Scheduled daily wake/start at 09:14 AM (caffeinate -i -s -u -> --wait-until 09:15:05)."

if [[ "${SKIP_WAKE}" -eq 0 ]]; then
    echo ""
    echo "Current scheduled power events:"
    pmset -g sched || true
    echo ""
    echo "Configuring macOS wake-from-sleep at 09:14:00 AM Mon-Fri (requires sudo)..."
    sudo pmset repeat wakeorpoweron MTWRF 09:14:00
    echo "Updated power schedule:"
    pmset -g sched
else
    echo ""
    echo "Skipped pmset wake configuration (--no-wake)."
    echo "To wake your Mac automatically when asleep, run:"
    echo "  sudo pmset repeat wakeorpoweron MTWRF 09:14:00"
fi
