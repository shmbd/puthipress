#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
  echo "[PuthiPress] Python 3.10+ was not found."
  echo "Install it from https://www.python.org/downloads/ or run: brew install python"
  read -r -p "Press Enter to close..."
  exit 1
fi

if [ ! -x ".venv/bin/python" ]; then
  echo "[PuthiPress] First-time setup: creating virtual environment..."
  python3 -m venv .venv
  echo "[PuthiPress] Installing required packages (one-time)..."
  .venv/bin/python -m pip install --upgrade pip >/dev/null
  .venv/bin/pip install -r requirements.txt
fi

exec .venv/bin/python run.py
