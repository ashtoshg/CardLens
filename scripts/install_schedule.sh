#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${PROJECT_DIR}/.venv/bin/python"
LOG_DIR="${PROJECT_DIR}/logs"
PLIST_LABEL="com.cardlens.spend-tracker"
PLIST_PATH="${HOME}/Library/LaunchAgents/${PLIST_LABEL}.plist"

HOUR="${1:-9}"
MINUTE="${2:-0}"

if [[ ! -x "${PYTHON_BIN}" ]]; then
  echo "Error: Virtualenv python not found at ${PYTHON_BIN}. Create .venv and install requirements first."
  exit 1
fi

mkdir -p "${LOG_DIR}" "${HOME}/Library/LaunchAgents"

cat > "${PLIST_PATH}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${PLIST_LABEL}</string>

    <key>ProgramArguments</key>
    <array>
        <string>${PYTHON_BIN}</string>
        <string>-m</string>
        <string>src.main</string>
        <string>sync</string>
    </array>

    <key>WorkingDirectory</key>
    <string>${PROJECT_DIR}</string>

    <key>StartCalendarInterval</key>
    <dict>
        <key>Hour</key>
        <integer>${HOUR}</integer>
        <key>Minute</key>
        <integer>${MINUTE}</integer>
    </dict>

    <key>StandardOutPath</key>
    <string>${LOG_DIR}/daily_run.log</string>

    <key>StandardErrorPath</key>
    <string>${LOG_DIR}/daily_run.err.log</string>

    <key>RunAtLoad</key>
    <false/>
</dict>
</plist>
EOF

# Reload LaunchAgent cleanly
launchctl bootout "gui/$(id -u)" "${PLIST_PATH}" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "${PLIST_PATH}"

echo "Installed daily launchd job: ${PLIST_LABEL}"
echo "Schedule : Every day at $(printf '%02d:%02d' "${HOUR}" "${MINUTE}") (runs automatically on wake if Mac was asleep)"
echo "Logs     : ${LOG_DIR}/daily_run.log"
echo "Test now : launchctl kickstart -k gui/$(id -u)/${PLIST_LABEL}"
