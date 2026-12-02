#!/usr/bin/env bash
# CarCare+ live OBD dashboard — one-command start (macOS / Linux).
#   ./start.sh                          start, then open http://127.0.0.1:8000 in Chrome
#   ./start.sh --serial /dev/cu.OBDII   start and connect the paired scanner
#   ./start.sh --sim                    start with the simulated car connected
#   ./start.sh --list-ports
set -euo pipefail
cd "$(dirname "$0")"
PY=.venv/bin/python
if [ ! -x "$PY" ]; then
  echo "First run: creating a Python environment in obd/.venv…"
  python3 -m venv .venv
fi
if ! "$PY" -c "import aiohttp, serial" 2>/dev/null; then
  echo "Installing the dashboard's packages (about a minute)…"
  "$PY" -m pip install --quiet --upgrade pip || true
  "$PY" -m pip install --quiet --retries 10 --timeout 60 -r requirements.txt
  # Optional extra for asking Claude about the car; needs Python 3.10+, skipped otherwise.
  if "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
    "$PY" -m pip install --quiet --retries 10 --timeout 60 -r requirements-mcp.txt \
      || echo "(Optional 'ask Claude' package didn't install — the dashboard works without it.)"
  fi
  echo "Done."
fi
exec "$PY" server.py "$@"
