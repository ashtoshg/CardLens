#!/usr/bin/env bash
# One-command standalone launcher for CardLens (macOS / Linux)
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${PROJECT_DIR}"

PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! command -v "${PYTHON_BIN}" >/dev/null 2>&1; then
  echo "Error: python3 not found. Please install Python 3.10+ first."
  exit 1
fi

if [[ ! -d ".venv" ]]; then
  echo "Creating local Python virtual environment (.venv)..."
  "${PYTHON_BIN}" -m venv .venv
fi

echo "Ensuring dependencies are installed..."
.venv/bin/pip install --quiet --upgrade pip
.venv/bin/pip install --quiet -r requirements.txt

PORT="${PORT:-8000}"
echo ""
echo "Starting CardLens at http://127.0.0.1:${PORT}"
echo "Press Ctrl+C to stop."
echo ""
exec .venv/bin/uvicorn web.app:app --host 127.0.0.1 --port "${PORT}"
