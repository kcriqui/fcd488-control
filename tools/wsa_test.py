"""Bench experiment (2026-12-14): what does QSP's (wsaon)/(wsaoff) tag mean?

Reads GP, GC and QSP as fast as the link allows (about every 0.2 s) through a warm-up,
a long hold at 22 mW and a series of power steps, to see whether QSP field 2 (the live
waveguide target) stops moving whenever the tag says wsaoff. The findings are written up at
QSP in fcd488_protocol.py.

SAFETY: this switches the laser on and off and steps the power. Run it only with the output
into a power sensor (or a beam dump) and the operator's OK, and close the GUI first. It
sends only reads plus LON, LOFF and SM P, and always tries LOFF on the way out. The steps
end at 22 mW, the bench lasers' stored setpoint. If it is stopped part-way (Ctrl-C, an
error, a warm-up that never finishes), it sends LOFF and then puts back the power setpoint
it read at the start (bench: SM is accepted with the laser off). Stopping this script
part-way hasn't been tried on a real laser: the last line printed shows what it then reports.

    python tools/wsa_test.py [/dev/ttyUSB0] [hold_minutes]

Writes logs/<time>_wsa_test.csv and a _serial.log trace.
"""

from __future__ import annotations

import csv
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fcd488_protocol import (RUN_POWER_MODE, FCD488, LaserError, LinkError,  # noqa: E402
                             SerialTransport, parse_gs)

PORT = sys.argv[1] if len(sys.argv) > 1 else "/dev/ttyUSB0"
HOLD_MIN = float(sys.argv[2]) if len(sys.argv) > 2 else 10
LOGS = Path(__file__).resolve().parent.parent / "logs"
LOGS.mkdir(exist_ok=True)
stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
trace_file = open(LOGS / f"{stamp}_wsa_test_serial.log", "w", buffering=1)
csv_file = open(LOGS / f"{stamp}_wsa_test.csv", "w", newline="", buffering=1)
writer = csv.writer(csv_file)
writer.writerow(["time", "t_s", "phase", "GP", "GC", *(f"qsp{i}" for i in range(1, 8)), "wsa", "winf"])

t = SerialTransport(PORT, trace=lambda line: trace_file.write(
    f"{datetime.now():%H:%M:%S.%f}"[:-3] + " " + line + "\n"))
laser = FCD488(t)
t0 = time.monotonic()
phase = "start"
WARMUP_LIMIT_S = 1200         # a cold start takes ~85 s; allow plenty
start_sp = None               # the power setpoint before anything is changed
last_sp = None                # the power setpoint last sent with SM P


def note(text: str) -> None:
    print(f"{datetime.now():%H:%M:%S} {text}", flush=True)


def fast_sample() -> tuple[float | None, float | None, list[str], str]:
    try:
        gp = laser.read_number("GP")
    except (LaserError, LinkError, ValueError):
        gp = None
    try:
        gc = laser.read_number("GC")
    except (LaserError, LinkError, ValueError):
        gc = None
    raw = laser.raw("QSP")
    nums, wsa, winf = [], "", ""
    for part in raw.replace("\r", "").split("\n"):
        part = part.strip().rstrip("#")
        if part.startswith("(qsp)"):
            nums = [x.strip() for x in part[5:].split(";")]
        elif part.startswith("(wsa"):
            wsa = part.strip("()")
        elif part.startswith("(winf"):
            winf = part.strip("()")
    nums += [""] * (7 - len(nums))
    writer.writerow([f"{datetime.now():%H:%M:%S.%f}"[:-4], f"{time.monotonic() - t0:.2f}", phase,
                     gp, gc, *nums[:7], wsa, winf])
    return gp, gc, nums, wsa


def run_for(seconds: float) -> None:
    end = time.monotonic() + seconds
    last_note, last_wsa = 0.0, None
    while time.monotonic() < end:
        gp, gc, nums, wsa = fast_sample()
        now = time.monotonic()
        if wsa != last_wsa or now - last_note > 30:
            note(f"{phase:12s} P {gp} mW  I {gc} mA  q2 {nums[1]}  q7 {nums[6]}  {wsa}")
            last_note, last_wsa = now, wsa


def command(cmd: str) -> None:
    global last_sp
    if cmd.startswith("SM P "):
        last_sp = float(cmd.split()[2])
    note(f"> {cmd}  -> {laser.raw(cmd)!r}")


def run_code() -> int | None:
    gs = parse_gs(laser.raw("GS"))
    return int(gs["run_code"]) if gs else None


try:
    laser.raw("SE OFF")
    try:
        start_sp = laser.read_number("GPS")
    except (LaserError, LinkError, ValueError):
        pass
    note(f"stored power setpoint: {start_sp} mW")
    phase = "warmup"
    command("LON")
    deadline = time.monotonic() + WARMUP_LIMIT_S
    while run_code() != RUN_POWER_MODE:
        if time.monotonic() > deadline:
            # Don't start stepping the power on a laser that isn't running normally.
            raise SystemExit(f"warm-up not done after {WARMUP_LIMIT_S} s: stopping")
        run_for(3)
    note(f"warm-up done, run code {run_code()}")

    phase = "hold 22mW"
    run_for(HOLD_MIN * 60)

    for p in (15, 22, 18, 22, 10, 22):
        phase = f"step {p}mW"
        command(f"SM P {p}")
        run_for(45)
finally:
    phase = "off"
    try:
        command("LOFF")
        if start_sp is not None and last_sp is not None and last_sp != start_sp:
            command(f"SM P {start_sp:g}")    # stopped part-way: see SAFETY above
        run_for(60)
    finally:
        note(f"power setpoint now {laser.raw('GPS')!r}; mode {laser.raw('GM')!r}")
        t.close()
        note(f"logs: {csv_file.name}")
