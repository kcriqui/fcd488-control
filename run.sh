#!/usr/bin/env bash
# Start FCD488 Control from source on Linux.
#
#   ./run.sh                 start the GUI
#   ./run.sh --simulator     any options are passed on (see fcd488_control.py)
#
# The first run creates a private Python environment (.venv) in this folder and installs
# requirements.txt into it; later runs reinstall only when requirements.txt has changed.
# Needs python3 with venv (Mint/Ubuntu: sudo apt install python3-venv libxcb-cursor0),
# and serial-port access (sudo usermod -aG dialout $USER, then log out and back in).
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")"
VENV=.venv
STAMP="$VENV/.requirements-installed"

if [ ! -x "$VENV/bin/python" ]; then
    echo "Setting up $VENV (first run)..."
    python3 -m venv "$VENV"
fi
if [ ! -f "$STAMP" ] || [ requirements.txt -nt "$STAMP" ]; then
    echo "Installing the Python packages from requirements.txt..."
    "$VENV/bin/python" -m pip install --quiet --upgrade pip
    "$VENV/bin/python" -m pip install --quiet -r requirements.txt
    touch "$STAMP"
fi

exec "$VENV/bin/python" fcd488_control.py "$@"
