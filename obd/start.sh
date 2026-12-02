#!/usr/bin/env bash
# CarCare+ live OBD dashboard — one-command start (macOS / Linux).
#   ./start.sh            start the server, then open http://127.0.0.1:8000 in Chrome
#   ./start.sh --sim      start with the simulated car connected
#   ./start.sh --list-ports
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  echo "First run: creating a Python environment in obd/.venv and installing packages…"
  python3 -m venv .venv
  .venv/bin/python -m pip install --quiet --upgrade pip
  .venv/bin/python -m pip install --quiet -r requirements.txt
fi
exec .venv/bin/python server.py "$@"
