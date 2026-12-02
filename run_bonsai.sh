#!/usr/bin/env bash
# Start Bonsai on Linux/macOS. First run creates the virtual environment.
# Usage: ./run_bonsai.sh [--port 8080]
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x .venv/bin/python ]; then
    echo "Creating virtual environment..."
    python3 -m venv .venv
    .venv/bin/python -m pip install --upgrade pip
    .venv/bin/python -m pip install -r requirements.txt
fi

exec .venv/bin/python -m bonsai "$@"
