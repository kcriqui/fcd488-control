# FCD488 Control

GUI (Python, PySide6 + pyqtgraph) to control JDSU/Lumentum FCD488 488 nm lasers over RS-232 and chart diode current and output power live. Runs on Windows and Linux, from source or as the packaged builds in the GitHub releases; tested from source on two real FCD488s (firmware Ver 2.21).

## Rules
- **Be cautious with** `SLC` (sets the diode current in raw units) and the undocumented `SCM`, `CSP`, `SLP`, `PSP` (probably service/calibration settings): they change a laser's configuration and are only partly understood, so try them only on an expendable/experimental laser with the operator's OK — never on a working unit. `SB` changes the baud rate and cuts the link, so avoid it regardless. The GUI's Console blocks all of these and `PWD` by default (`BLOCKED_COMMANDS`).
- Switching a real laser on/off or changing its setpoints needs the operator's OK for that session; read-only queries don't. The laser is Class 3B.
- Anything not confirmed on a real laser stays labelled unverified.
- Run `python3 test_fcd488_protocol.py` before committing protocol changes (stdlib only, no hardware).
- If `.claude/memory/` exists (maintainer's private notes, gitignored), `git pull`, then read `.claude/memory/status.md` at the start of a session and save new notes there.

## Docs (read as needed)
- [README.md](README.md): features, wiring, polling, logs, what's confirmed on hardware, how the builds are made, file layout
- [docs/sapphire-commands.md](docs/sapphire-commands.md): the Coherent Sapphire commands the FCD488 also accepts
- `.claude/memory/` (private, if present): status, decisions, hardware observations, gotchas, sources
