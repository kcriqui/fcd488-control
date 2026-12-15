"""Bench experiment (2026-12-14): work out what QSP's seven numbers are.

Logs the QSP reply next to the ordinary readbacks while the laser is switched on, stepped
through power setpoints (15, 10, 22 mW) and current setpoints, and switched off. The
findings are written up at QSP in fcd488_protocol.py.

SAFETY: this switches the laser on and off and changes its mode. Run it only with the
output into a power sensor (or a beam dump) and the operator's OK, and close the GUI first
(the port is opened exclusively). It sends only reads plus LON, LOFF and SM, and always
tries LOFF on the way out. The stored setpoints are put back at the end; if it is stopped
part-way (Ctrl-C, an error, a warm-up that never finishes), it sends LOFF first and puts
them back after. That second order hasn't been run on a real laser (whether SM is accepted
with the laser off is unverified): the last line printed shows what the laser then reports.

    python tools/qsp_experiment.py [/dev/ttyUSB0]

Writes logs/<time>_qsp_experiment.csv and a _serial.log trace.
"""

from __future__ import annotations

import csv
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fcd488_protocol import (RUN_POWER_MODE, FCD488, LaserError, LinkError,  # noqa: E402
                             SerialTransport, parse_gs, parse_mode)

PORT = sys.argv[1] if len(sys.argv) > 1 else "/dev/ttyUSB0"
LOGS = Path(__file__).resolve().parent.parent / "logs"
LOGS.mkdir(exist_ok=True)
stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
trace_file = open(LOGS / f"{stamp}_qsp_experiment_serial.log", "w", buffering=1)
csv_file = open(LOGS / f"{stamp}_qsp_experiment.csv", "w", newline="", buffering=1)

READS = ("GP", "GC", "GPS", "GCS", "GLT", "GLTS", "GWT", "GWTS", "GBT", "GLTC", "GWTC")
writer = csv.writer(csv_file)
writer.writerow(["time", "t_s", "phase", "run_code", "mode", "mode_value", *READS,
                 *(f"qsp{i}" for i in range(1, 8)), "qsp_tags", "qsp_raw"])

t = SerialTransport(PORT, trace=lambda line: trace_file.write(
    f"{datetime.now():%H:%M:%S.%f}"[:-3] + " " + line + "\n"))
laser = FCD488(t)
t0 = time.monotonic()
phase = "start"
WARMUP_LIMIT_S = 1200         # a cold start takes ~85 s; allow plenty
pwr_sp = cur_sp = None        # the laser's stored setpoints, read before anything is changed
setpoints_changed = False     # an SM command has been sent
restored = False


def note(text: str) -> None:
    print(f"{datetime.now():%H:%M:%S} {text}", flush=True)


def num(cmd: str):
    try:
        return laser.read_number(cmd)
    except (LaserError, LinkError, ValueError):
        return None


def sample() -> dict:
    row = {"phase": phase}
    gs = parse_gs(laser.raw("GS"))
    row["run_code"] = int(gs["run_code"]) if gs else None
    row["mode"], row["mode_value"] = parse_mode(laser.raw("GM"))
    for cmd in READS:
        row[cmd] = num(cmd)
    raw = laser.raw("QSP")
    nums, tags = [], []
    for part in raw.replace("\r", "").split("\n"):
        part = part.strip().rstrip("#")
        if part.startswith("(qsp)"):
            nums = [x.strip() for x in part[5:].split(";")]
        elif part:
            tags.append(part)
    nums += [""] * (7 - len(nums))
    writer.writerow([f"{datetime.now():%H:%M:%S}", f"{time.monotonic() - t0:.1f}", phase,
                     row["run_code"], row["mode"], row["mode_value"],
                     *(row[c] for c in READS), *nums[:7], " ".join(tags), raw])
    row["qsp"] = nums[:7]
    row["tags"] = tags
    return row


def log_for(seconds: float, every: float = 3.0) -> dict:
    end = time.monotonic() + seconds
    row = {}
    while time.monotonic() < end:
        row = sample()
        note(f"{phase:14s} run {row['run_code']} {row['mode']} P {row['GP']} mW "
             f"I {row['GC']} mA  QSP {';'.join(row['qsp'])} {' '.join(row['tags'])}")
        time.sleep(every)
    return row


def command(cmd: str) -> None:
    global setpoints_changed
    if cmd.startswith("SM "):
        setpoints_changed = True
    reply = laser.raw(cmd)
    note(f"> {cmd}  -> {reply!r}")


def restore() -> None:
    """Put the stored setpoints back, ending in power mode."""
    global restored
    if cur_sp:
        command(f"SM I {cur_sp:g}")
    command(f"SM P {pwr_sp or 22:g}")
    restored = True


try:
    laser.raw("SE OFF")
    pwr_sp, cur_sp = num("GPS"), num("GCS")
    note(f"stored setpoints: {pwr_sp} mW, {cur_sp} mA")

    phase = "off"
    log_for(30)

    phase = "warmup"
    command("LON")
    deadline = time.monotonic() + WARMUP_LIMIT_S
    while log_for(3)["run_code"] != RUN_POWER_MODE:
        if time.monotonic() > deadline:
            # Don't start stepping setpoints on a laser that isn't running normally.
            raise SystemExit(f"warm-up not done after {WARMUP_LIMIT_S} s: stopping")
    phase = "stable 22mW"
    row22 = log_for(60)

    for p in (15, 10, 22):
        phase = f"P {p} mW"
        command(f"SM P {p}")
        last = log_for(60)
        if p == 15:
            i15 = last["GC"]
    i22 = row22["GC"] or last["GC"]

    # Current mode only at currents the laser itself used for 15 and 22 mW.
    for i in (i15, i22):
        if i:
            phase = f"I {i:.0f} mA"
            command(f"SM I {i:.1f}")
            log_for(60)

    phase = "restore"
    restore()
    log_for(30)
finally:
    phase = "off after"
    try:
        command("LOFF")
        if setpoints_changed and not restored:    # stopped part-way: see SAFETY above
            restore()
        log_for(60)
    finally:
        note(f"stored setpoints now: {num('GPS')} mW, {num('GCS')} mA; mode {laser.raw('GM')!r}")
        t.close()
        note(f"logs: {csv_file.name}")
