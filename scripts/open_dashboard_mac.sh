#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

bash "$SCRIPT_DIR/start_mac.sh"

if [[ -x "$ROOT_DIR/.venv/bin/python3" ]]; then
  PY="$ROOT_DIR/.venv/bin/python3"
elif command -v python3 >/dev/null 2>&1; then
  PY="$(command -v python3)"
else
  PY="python3"
fi

PANEL_PORT="$(cd "$ROOT_DIR" && "$PY" -c "from src.config import PANEL_PORT; print(PANEL_PORT)" 2>/dev/null || echo 7788)"
open "http://127.0.0.1:${PANEL_PORT}"
