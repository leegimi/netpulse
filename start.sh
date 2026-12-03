#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

if [[ ! -x "$ROOT/.venv/bin/python" ]]; then
  echo "[NetPulse] Initializing .venv ..."
  python3 -m venv .venv
  "$ROOT/.venv/bin/python" -m pip install -r requirements.txt
fi

echo "[NetPulse] Starting NetPulse on http://127.0.0.1:8765 ..."
exec "$ROOT/.venv/bin/python" "$ROOT/run.py" "$@"
