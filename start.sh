#!/usr/bin/env bash
# One-command standalone launcher for CardLens (macOS / Linux)
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${PROJECT_DIR}"

check_py311() {
  local bin="$1"
  command -v "${bin}" >/dev/null 2>&1 || return 1
  "${bin}" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1
}

PYTHON_BIN="${PYTHON_BIN:-}"
if [[ -n "${PYTHON_BIN}" ]]; then
  if ! check_py311 "${PYTHON_BIN}"; then
    echo "Error: ${PYTHON_BIN} is missing or older than Python 3.11."
    exit 1
  fi
else
  for candidate in python3.13 python3.12 python3.11 /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.11 /usr/local/bin/python3.12 /usr/local/bin/python3.11 python3; do
    if check_py311 "${candidate}"; then
      PYTHON_BIN="${candidate}"
      break
    fi
  done
fi

if [[ -z "${PYTHON_BIN}" ]]; then
  echo "Error: Python 3.11+ is required (macOS default /usr/bin/python3 is 3.9)."
  echo "  • macOS (Homebrew): brew install python@3.12"
  echo "  • Or run with Docker: docker compose up --build"
  exit 1
fi

if [[ ! -d ".venv" ]] || ! check_py311 ".venv/bin/python"; then
  echo "Creating local Python virtual environment (.venv) with $("${PYTHON_BIN}" --version)..."
  rm -rf .venv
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
