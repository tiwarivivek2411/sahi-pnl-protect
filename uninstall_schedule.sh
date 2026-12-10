#!/usr/bin/env bash
set -euo pipefail

LABEL="com.sahi.pnlprotect"
PLIST_PATH="${HOME}/Library/LaunchAgents/${LABEL}.plist"
SKIP_WAKE=0

usage() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Unload and remove the Sahi P&L Protect LaunchAgent and optionally cancel
the recurring pmset wake schedule.

Options:
  --no-wake    Skip 'sudo pmset repeat cancel'
  -h, --help   Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --no-wake)
            SKIP_WAKE=1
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
    echo "Error: uninstall_schedule.sh is for macOS only." >&2
    exit 1
fi

if [[ "${EUID}" -eq 0 ]]; then
    echo "Error: Do not run this script with sudo." >&2
    exit 1
fi

USER_DOMAIN="gui/$(id -u)"
if launchctl bootout "${USER_DOMAIN}/${LABEL}" >/dev/null 2>&1; then
    echo "Unloaded ${LABEL} via launchctl bootout."
elif [[ -f "${PLIST_PATH}" ]] && launchctl unload -w "${PLIST_PATH}" >/dev/null 2>&1; then
    echo "Unloaded ${LABEL} via launchctl unload."
else
    echo "LaunchAgent ${LABEL} was not actively loaded."
fi

if [[ -f "${PLIST_PATH}" ]]; then
    rm -f "${PLIST_PATH}"
    echo "Removed ${PLIST_PATH}"
else
    echo "No plist found at ${PLIST_PATH}"
fi

if [[ "${SKIP_WAKE}" -eq 0 ]]; then
    echo "Canceling recurring pmset wake schedule (requires sudo)..."
    sudo pmset repeat cancel
    pmset -g sched || true
else
    echo "Skipped pmset repeat cancel (--no-wake)."
fi
