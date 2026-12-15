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

# The environment is usable once it is a real one (pyvenv.cfg: without that file its python
# is just the system's) with its own python and a pip that runs. This is only asked until
# the packages have been installed (the stamp file): from then on it has worked once, and
# later starts don't pay for the check.
venv_usable() {
    [ -f "$VENV/pyvenv.cfg" ] && [ -x "$VENV/bin/python" ] \
        && "$VENV/bin/python" -m pip --version >/dev/null 2>&1
}

if [ ! -f "$STAMP" ] && ! venv_usable; then
    echo "Setting up $VENV (first run)..."
    # Without the python3-venv package, "python3 -m venv" stops half-way and leaves a
    # .venv that has python but no pip. Such a leftover (from this run or an earlier one)
    # is removed, or every later run would skip this step and then fail at pip.
    rm -rf "$VENV"
    if ! python3 -m venv "$VENV"; then
        rm -rf "$VENV"
        echo "Could not create the Python environment. On Mint/Ubuntu, install venv with:" >&2
        echo "    sudo apt install python3-venv" >&2
        echo "then run ./run.sh again." >&2
        exit 1
    fi
fi
if [ ! -f "$STAMP" ] || [ requirements.txt -nt "$STAMP" ]; then
    echo "Installing the Python packages from requirements.txt..."
    "$VENV/bin/python" -m pip install --quiet --upgrade pip
    "$VENV/bin/python" -m pip install --quiet -r requirements.txt
    touch "$STAMP"
fi

# Qt 6.5+ needs libxcb-cursor0 to open windows under X11; without it Qt aborts with a long
# "could not load the Qt platform plugin xcb" message. Say what to install instead.
# (The ldconfig output is captured first: piping it into "grep -q" fails under pipefail,
# because grep stops reading at the first match.)
if [ -n "${DISPLAY:-}" ] && [ -z "${QT_QPA_PLATFORM:-}" ] && command -v ldconfig >/dev/null \
        && [[ "$(ldconfig -p)" != *libxcb-cursor.so.0* ]]; then
    echo "FCD488 Control needs the system library libxcb-cursor0. Install it with:" >&2
    echo "    sudo apt install libxcb-cursor0" >&2
    exit 1
fi

exec "$VENV/bin/python" fcd488_control.py "$@"
