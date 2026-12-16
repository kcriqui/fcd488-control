#!/usr/bin/env bash
# Builds the single-file Linux program into ./dist:
#   dist/FCD488-Control                        the program: one executable file
#   dist/licenses/                             licence texts of everything inside it
#   dist/FCD488-Control-linux-x86_64.tar.gz    both, for passing on
#
# Run it on Debian, Ubuntu or Mint (it looks up each bundled system library's package to
# get its licence text). Needs python3 with venv, and binutils (ldd, objdump). The result
# runs on systems at least as new as the one it was built on: the build prints the glibc
# version it needs.
#
# linux.spec is the recipe; collect_licenses.py decides what is left out and why.
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")"
VENV=.build-venv

python3 -m venv "$VENV"
"$VENV/bin/python" -m pip install --quiet --upgrade pip
"$VENV/bin/python" -m pip install --quiet -r requirements.txt pyinstaller
"$VENV/bin/pyinstaller" --noconfirm linux.spec

machine=$(uname -m)
archive="dist/FCD488-Control-linux-$machine.tar.gz"
rm -f "$archive"
tar -czf "$archive" --owner=0 --group=0 -C dist FCD488-Control licenses

echo
echo "Built: $PWD/dist/FCD488-Control"
echo "Archive: $PWD/$archive"
