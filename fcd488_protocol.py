"""Talking to a JDSU / Lumentum FCD488 laser over RS-232: the serial link, reply parsing,
decoding of the laser's status replies, and a small driver class (FCD488).

This module has no Qt imports, so it can be used from scripts (see tools/) and tested on
its own (test_fcd488_protocol.py). The simulated laser is in fcd488_simulator.py, and the
alarm/warning/stability logic in fcd488_monitoring.py.

Sources
-------
The command set comes from the FCD488 User's Manual (JDSU 21097631 Rev 001, not included)
and the laser's own HELP list. Everything marked "bench" below was seen on two real FCD488s
(firmware "Ver 2.21") in December 2026, where it differs from or adds to the manual.

Names used in this code
-----------------------
  LD   laser diode: the 976 nm pump diode (commands GLT, GLTS, GLTC: its temperature,
       temperature setpoint and TEC current)
  WGP  the waveguide: the frequency-doubling crystal that turns the pump light into 488 nm
       (GWT, GWTS, GWTC). Its temperature has to sit at the phase-matching point, so the
       laser keeps adjusting it.
  TEC  thermoelectric cooler; a negative TEC current means it is cooling.
  base plate: the laser head's mounting plate (GBT); the manual wants it below 45 °C.

How the link behaves
--------------------
* 19200 baud 8N1 by default, no flow control. Commands are plain ASCII, long or short form
  (GET_CUR == GC), ended by a bare CR (bench: confirmed; CR is what HyperTerminal sends).
* Replies end with CR LF in the GUI's raw trace (bench). There is no ">" prompt, although
  the manual shows one, and the laser does not echo commands unless echo is turned on
  (SE ON; it is off by default, and the GUI sends SE OFF anyway).
* A reply arrives 70-100 ms after the command (bench). Numbers come with or without units:
  "0.0", "0.000", "22.0 mW", "469.2 mA", "20.00 C" (bench).
* Errors look like "ERROR: SYNTAX" or "ERROR: VALUE_RANGE" (bench). Control commands
  answer "OK". During warm-up the laser refuses SM with "ERROR: Command ignored during
  warmup / Command failed", but obeys LOFF, and answers a second LON with "OK" (bench).
  With the laser off, SM is accepted (bench).
* "l=1" / "l=0" switch the laser on / off like LON / LOFF, and "l" alone switches it off
  (bench, 2026-12-15). They are in neither the manual nor HELP, and they answer with an
  empty line instead of "OK", so this program doesn't use them.
  They are Coherent Sapphire commands: see docs/sapphire-commands.md for the others.
* No command reports a serial number (bench: GV, VER, GS, QUERY, QSP, OT? and GOH tried).
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass

# ==========================================================================================
# Link settings and errors
# ==========================================================================================

EOL = "\r"                    # sent after every command (bench: a bare CR works)
BAUD_RATES = (9600, 19200, 38400)
DEFAULT_BAUD = 19200

# Any of these words in a reply means the laser rejected the command.
ERROR_TOKENS = ("VALUE_RANGE", "SYNTAX", "NO_PWD", "INTERNAL_ERROR", "ERROR")

# Commands the Console refuses to send, with the reason shown. All are in the laser's HELP
# list (bench), and none has been sent to a real laser: a typing slip next to SP, SC or SM
# must not be the first try. The manual documents SET_BAUD, lists SLC in its command summary
# (Table 8: sets the pump diode current and changes to current mode, "scale =
# current/0.0005") and mentions PWD only as the super user login that restricted commands
# need. SCM, CSP, SLP and PSP aren't in it. Long and short names are both listed; SLC, CSP,
# SLP, PSP and PWD have no long name in HELP.
BLOCKED_COMMANDS = {
    "PWD": "the super user login for restricted commands",
    "SB": "changes the baud rate, which cuts this link",
    "SET_BAUD": "changes the baud rate, which cuts this link",
    "SCM": "an undocumented setting (SET_COMP_MODE)",
    "SET_COMP_MODE": "an undocumented setting",
    "SLC": "sets the diode current in raw units and changes to current mode",
    "CSP": "undocumented, probably a service or calibration setting",
    "SLP": "undocumented, probably a service or calibration setting",
    "PSP": "undocumented, probably a service or calibration setting",
}

# The highest power setpoint the laser accepts. Bench 2026-12-14: GPL (power limit) reports
# 25 mW, but "SM P 25" was answered "ERROR: VALUE_RANGE" and the output stayed at 22 mW.
# Worse, GM then reported "MODE: P 25.00 mW": a rejected setpoint is still stored and
# reported. So power setpoints are capped here, whatever the laser reports.
PWR_MAX_MW = 22.0


class LaserError(Exception):
    """The laser answered with an error, e.g. "ERROR: VALUE_RANGE"."""


class LinkError(Exception):
    """No usable reply from the laser (silence, or not the reply we expected)."""


class NotAnFCD488(Exception):
    """The port answered, but not like an FCD488."""


# ==========================================================================================
# Reply parsing
# ==========================================================================================

_NUMBER = re.compile(r"[-+]?\d+(?:\.\d+)?")


def clean_reply(raw: str, command: str = "") -> str:
    """Remove line endings, blank lines, ">" prompts and an echo of the command we sent.

    Lines are split on both CR and LF, so bare-CR and CR LF replies both work."""
    lines = []
    for line in raw.replace("\r", "\n").split("\n"):
        line = line.strip().lstrip(">").strip()
        if not line:
            continue
        if command and line.upper() == command.strip().upper():
            continue    # the laser echoed our command back (echo on)
        lines.append(line)
    return "\n".join(lines)


def check_error(reply: str) -> None:
    """Raise LaserError if the reply is an error message."""
    upper = reply.upper()
    if any(token in upper for token in ERROR_TOKENS):
        raise LaserError(reply)


def parse_number(reply: str) -> float:
    """The first number in a reply: '501.2 mA' -> 501.2, '-305.0 mA' -> -305.0, '0' -> 0.0."""
    check_error(reply)
    match = _NUMBER.search(reply)
    if not match:
        raise LinkError(f"no number in reply {reply!r}")
    return float(match.group())


def parse_mode(reply: str) -> tuple[str | None, float | None]:
    """GET_MODE (GM) -> ("P" or "I" or None, setpoint or None).

    The manual shows both 'MODE: I 500mA' and 'MODE_PWR'; the bench lasers answer
    'MODE: I 469.20 mA' and 'MODE: P 22.00 mW'."""
    check_error(reply)
    upper = reply.upper()
    mode = None
    if re.search(r"\bMODE[:_\s]*(PWR|P)\b", upper):
        mode = "P"
    elif re.search(r"\bMODE[:_\s]*(CUR|I)\b", upper):
        mode = "I"
    match = _NUMBER.search(reply)
    return mode, (float(match.group()) if match else None)


def parse_alarms(reply: str) -> list[str]:
    """GET_ALARM (GA) -> list of alarm codes, e.g. 'CUR; INTERLOCK' -> ['CUR', 'INTERLOCK'].

    With no alarms the bench lasers answer ' OK' (with a leading space). An empty reply,
    'NONE' or 'NO ALARM' are treated the same, in case other firmware says so.

    Only a reply that is an error message as a whole raises LaserError ("ERROR: SYNTAX", or
    one of the manual's bare error words). check_error() isn't used here, because it looks
    for those words anywhere in the reply: an alarm code that merely contained "ERROR"
    would then be taken for a rejected command, and the alarm would never be shown. Only
    CUR and INTERLOCK are documented alarm codes, so other texts must be expected."""
    text = reply.strip().upper()
    if text.startswith("ERROR") or text in ERROR_TOKENS:
        raise LaserError(reply)
    items = [a.strip().upper() for a in re.split(r"[;,\n]", reply)]
    return [a for a in items if a and a not in ("NONE", "OK", "NO ALARM", "NO_ALARM")]


def is_ok(reply: str) -> bool:
    """True if a control command was acknowledged."""
    return reply.strip().upper().startswith("OK")


FCD488_VERSION_RE = re.compile(r"^\s*Ver\s*\d+(\.\d+)?", re.IGNORECASE)


def is_fcd488_version(reply: str) -> bool:
    """True if a GET_VERSION (GV) reply looks like an FCD488's (both bench lasers: 'Ver 2.21')."""
    return bool(FCD488_VERSION_RE.match(reply or ""))


# ==========================================================================================
# GET_STATUS (GS): one reply with most of the laser's state
# ==========================================================================================
#
# GS isn't described in the manual. It answers 22 numbers separated by ';'. Decoded on the
# bench (2026-12-14) from a logged cold start, comparing each field with the ordinary reads:
#
#    1 diode temperature setpoint (= GLTS)      12 raw value, saturates at 4095 (monitor
#    2 diode temperature (= GLT)                   photodiode?; = QUERY item 13)
#    3 waveguide temperature setpoint (live,    13 unknown, roughly follows the current
#      unlike GWTS)                             14 noise, 0-3
#    4 waveguide temperature (= GWT)            15 run code, see below
#    5 base-plate temperature (= GBT)           16 start-up timer: counts 1, 2, ... 44 from
#    6 power setpoint of the current start-up      LASER ON, then 360 once warmed up
#      stage (8, 18, 3, then 22 mW)             17 flickers between 1 and 10
#    7 output power (= GP)                      18 always 0
#    8 current setpoint (= GCS)                 19 unknown
#    9 diode current (= GC)                     20 current limit (= GCL, 850)
#   10 diode TEC current (= GLTC)               21 power limit (= GPL, 25)
#   11 waveguide TEC current (= GWTC)           22 phase: 8 off, 11 and then 10 while on
#
# Field 15, the run code, is the one the GUI relies on. QUERY item 10 carries the same code.
#   0  warming up after LASER ON (also seen before the first LASER ON)
#   5  warmed up, running in power mode
#   2  running in current mode
#   1  stopped after LASER OFF
# On two lasers the change from 0 to 5 came in the same second as the top rear LED going
# from blinking red/green to solid green, so this is the laser's own "warm-up done" signal.
# Field 22 is not: on laser 1's cold start it went from 11 to 10 while the warm-up was still
# running, 25 s before the run code changed.

GS_FIELDS = ("ld_temp_sp", "ld_temp", "wgp_temp_sp", "wgp_temp", "base_temp",
             "stage_pwr_sp", "power", "cur_sp", "current", "ld_tec", "wgp_tec",
             "raw12", "raw13", "raw14", "run_code", "startup_timer", "raw17", "raw18",
             "raw19", "cur_limit", "pwr_limit", "phase")

RUN_WARMING_UP, RUN_STOPPED, RUN_CURRENT_MODE, RUN_POWER_MODE = 0, 1, 2, 5


def parse_gs(reply: str) -> dict[str, float] | None:
    """Parse a GS reply into named fields (GS_FIELDS), or None if it isn't one."""
    parts = reply.strip().split(";")
    if len(parts) != len(GS_FIELDS):
        return None
    try:
        return {name: float(value) for name, value in zip(GS_FIELDS, parts)}
    except ValueError:
        return None


def warmup_done(gs: dict | None) -> bool | None:
    """Whether the laser reports its warm-up done: True/False, or None without a GS reply.

    Only run code 0 means warming up. Current mode (2) counts as done: the laser doesn't
    run the warm-up search in current mode."""
    if gs is None:
        return None
    return int(gs["run_code"]) != RUN_WARMING_UP


# ==========================================================================================
# QSP ("query setpoints"): the laser's internal setpoints, live
# ==========================================================================================
#
# QSP isn't in the manual either (it is in HELP). A reply looks like
#
#     (qsp) 1100;3039;3481;25;107;1391;3603#
#     (wsaon)#
#     (winfoff)#
#
# Decoded on the bench (2026-12-14, laser 2, output into a power sensor; tools/qsp_experiment.py
# and tools/wsa_test.py), by stepping the laser through power and current setpoints:
#
#   1 ld_sp_raw       1100 = the diode temperature setpoint (20.00 °C); never changed.
#   2 wgp_target_raw  the waveguide temperature the laser is aiming for right now. Unlike
#                     GWTS, which only shows the stored value (and is updated only at the end
#                     of the warm-up), it follows everything the laser does:
#                     - the warm-up search: three passes, at 8, 18 and 3 mW, each sweeping
#                       the target up about 2 °C while looking for the best conversion;
#                     - a fixed offset per output power, about -0.021 °C per mW (less light
#                       in the crystal, less self-heating), applied whenever the power changes;
#                     - while stable, a -0.03 °C step every 10-14 s, back 3.4 s later. Each
#                       step is followed by a +2.4 mA bump in the diode current about 3 s
#                       later: the laser appears to nudge the waveguide and watch the current.
#                     Converted to °C with a fit against GWT over 133 steady readings:
#                     °C = 0.009994 * count + 8.958 (residual 0.008 °C).
#   3 raw3            3481 on every reading; unknown (a calibration value?).
#   4 pwr_full_scale  25 = the power limit in mW (same as GPL).
#   5 status          a bit field, same as QUERY item 8: 101 (0x65) off, 107 (0x6B) running
#                     in power mode, 105 (0x69) running in current mode.
#                       0x08 laser enabled (set by LASER ON)
#                       0x04 diode not driven (still set for the first seconds after LASER ON)
#                       0x02 power loop active (power mode)
#                       0x10 seen only during warm-up, while the waveguide temperature moves
#                       0x80 interlock open (bench 2026-12-15). Then 0x08 is clear, and
#                            133 (0x85) = paused: the laser was on, and comes back on by
#                                         itself when the interlock closes;
#                            229 (0xE5) = off: after LASER OFF it stays off when it closes.
#                       0x01 always set; 0x20, 0x40 set except while paused
#   6 cur_sp_raw      the current setpoint, 4.096 counts per mA (12 bits, 4096 = 1000 mA).
#   7 pwr_sp_raw      the power setpoint, 163.8 counts per mW (4095 = 25 mW).
#
# (wsaon)/(wsaoff): "wsaoff" shows while the waveguide target (field 2) is moving to a new
# value, for 0.2-2 s after each power change, LASER ON or LASER OFF. Too brief to be useful
# as a "settled" signal. (winfoff) never changed.

QSP_FIELDS = ("ld_sp_raw", "wgp_target_raw", "raw3", "pwr_full_scale", "status",
              "cur_sp_raw", "pwr_sp_raw")
WGP_COUNTS_SLOPE_C, WGP_COUNTS_OFFSET_C = 0.009994, 8.958    # field 2 -> °C
QSP_LASER_ENABLED = 0x08    # status bit: set by LASER ON, cleared by LASER OFF
QSP_INTERLOCK_OPEN = 0x80   # status bit
QSP_NOT_PAUSED = 0x60       # status bits: both clear while the open interlock pauses the laser


def parse_qsp(reply: str) -> dict | None:
    """Parse a QSP reply, or None if it isn't one.

    Adds 'wgp_target_c' (field 2 in °C) and, if present, 'wsa' (True for wsaon)."""
    result: dict = {}
    for part in reply.replace("\r", "\n").split("\n"):
        part = part.strip().rstrip("#").strip()
        if part.startswith("(qsp)"):
            values = [v.strip() for v in part[len("(qsp)"):].split(";")]
            if len(values) != len(QSP_FIELDS):
                return None
            try:
                result.update({name: int(v) for name, v in zip(QSP_FIELDS, values)})
            except ValueError:
                return None
        elif part in ("(wsaon)", "(wsaoff)"):
            result["wsa"] = part == "(wsaon)"
    if "wgp_target_raw" not in result:
        return None
    target_c = WGP_COUNTS_SLOPE_C * result["wgp_target_raw"] + WGP_COUNTS_OFFSET_C
    result["wgp_target_c"] = round(target_c, 2)
    return result


def laser_enabled(qsp: dict | None, gs: dict | None) -> bool | None:
    """Whether the laser is switched on, as the laser itself reports it: True from LASER ON
    until LASER OFF (warm-up included), False when off, None if the replies don't say.

    Taken from QSP's status bit 0x08. Bench: the status read 101 (bit clear) with the laser
    off and 107 / 105 while running; on the cold start the bit came on at LASER ON, before
    any light, and stayed set while the output dropped to 0 between the warm-up passes
    (status 123, 127, 111 on laser 1). So unlike the diode current it doesn't flicker
    during warm-up. Without a QSP reply the GS run code is used: 1 is off, 5 and 2 are on,
    and 0 says nothing (it is "warming up", but was also seen before the first LASER ON).

    A laser paused by an open interlock (status 133) counts as on: it starts emitting again
    by itself when the interlock closes, unless LASER OFF is sent first (status 229).

    Bench (2026-12-15): the bit had changed at the first QSP read after LON and after LOFF,
    0.11 s later. A shutdown by the laser itself hasn't been seen."""
    if qsp is not None:
        status = qsp["status"]
        paused = bool(status & QSP_INTERLOCK_OPEN) and not status & QSP_NOT_PAUSED
        return bool(status & QSP_LASER_ENABLED) or paused
    if gs is not None:
        run_code = int(gs["run_code"])
        if run_code == RUN_STOPPED:
            return False
        if run_code in (RUN_POWER_MODE, RUN_CURRENT_MODE):
            return True
    return None


# ==========================================================================================
# QUERY: the manual's status reply (Table 10)
# ==========================================================================================
#
# QUERY answers 13 numbers: '(query) 1400;3106;0;1610;-34;39;2;41;0;2;360;2;0#'. The manual's
# Table 10 gives their meaning, but its scaling doesn't all make sense (see decode_query),
# and the polarity of the ok/bad bits isn't stated: they are assumed 0 = ok, 1 = bad, which
# fits the manual's own example. GS and QSP above turned out to be easier to use.
#
# Bench (2026-12-14) meanings of the items the table lists as "N/A":
#   item 7  (digital input): 0 idle, 4 during start-up, 6 warmed up, 2 after LASER OFF
#           (and 2 in current mode)
#   item 8  (digital output): the same status bits as QSP field 5
#   item 10 the run code (= GS field 15)
#   item 11 the start-up timer (= GS field 16)
#   item 13 = GS field 12

# (bit, name, (text for 0, text for 1)); None means the polarity isn't documented.
_QUERY_DIGITAL_IN = (
    (0, "Unit power on/off", None), (1, "Laser emission on/off", None),
    (2, "Feedback mode", None), (3, "Analog laser power enable", None),
    (4, "Shorting link", None), (5, "Interlock chain in", None),
    (6, "TEC shutdown", ("SHUTDOWN", "normal")))
_QUERY_DIGITAL_OUT_1 = (
    (0, "Internal fault", ("ok", "BAD")),
    (1, "Light/current mode", ("current", "light (power)")),   # bench: 1 in power mode
    (2, "Crowbar", ("off", "ON")),
    (3, "LED laser emission", ("lit", "dark")),
    (4, "LED laser in spec", ("lit", "dark")),
    (5, "LED thermal fault", ("LIT", "dark")),
    (6, "LED internal fault", ("LIT", "dark")),
    (7, "Interlock fault", ("ok", "BAD")))
_QUERY_DIGITAL_OUT_2 = (
    (4, "Laser diode current status", ("ok", "BAD")),
    (5, "Laser power status", ("ok", "BAD")))


def parse_query(reply: str) -> list[int]:
    """The numbers in a QUERY reply (at least 9 of the 13 are required)."""
    check_error(reply)
    body = reply.replace("(query)", "").replace("#", "").strip()
    values = [int(v) for v in re.findall(r"[-+]?\d+", body)]
    if len(values) < 9:
        raise LinkError(f"QUERY reply has {len(values)} items, expected 13: {reply!r}")
    return values


def decode_query(reply: str) -> list[str]:
    """QUERY decoded per Table 10, one text line per item or bit. Partly unverified."""
    v = parse_query(reply)

    def bit_lines(value: int, table) -> list[str]:
        lines = []
        for bit, name, words in table:
            b = (value >> bit) & 1
            lines.append(f"    bit {bit} {name}: {b}" + (f" = {words[b]}" if words else ""))
        return lines

    # The manual's formula for item 6 gives implausible values (4.42 A for its own example).
    wgp_tec_formula = 1.5 + (1.5 - v[5] / 1000) / 0.5
    lines = [
        f" 1 Diode temperature: {v[0]} (scaling not given; ÷100 = {v[0] / 100:.2f} °C?)",
        f" 2 WGP temperature: {v[1] / 100:.2f} °C",
        f" 3 Output power: {v[2] * 60 / 4096:.2f} mW",
        f" 4 Pump diode current: {v[3] * 0.0005 * 1000:.1f} mA",
        f" 5 Diode TEC drive: {v[4]} (scaling not given)",
        f" 6 WGP TEC drive: {v[5]} (manual formula gives {wgp_tec_formula:.2f}; suspect)",
        f" 7 Digital input = {v[6]} (0b{v[6]:08b})", *bit_lines(v[6], _QUERY_DIGITAL_IN),
        f" 8 Digital output = {v[7]} (0b{v[7]:08b})", *bit_lines(v[7], _QUERY_DIGITAL_OUT_1),
        f" 9 Digital output = {v[8]} (0b{v[8]:08b})", *bit_lines(v[8], _QUERY_DIGITAL_OUT_2),
    ]
    if len(v) > 9:
        lines.append(f"10-13 (listed N/A): {'; '.join(map(str, v[9:]))}")
    if len(v) > 10:
        lines.append(f"    bench: item 10 is the run code (0 warming up, 5 power mode, "
                     f"2 current mode, 1 stopped) = {v[9]}; item 11 the start-up timer = {v[10]}")
    return lines


# ==========================================================================================
# The serial link
# ==========================================================================================

def trace_line(direction: str, data, elapsed_ms: float | None = None) -> str:
    """One line of the raw serial trace. The exact bytes are shown (repr), so line endings
    and framing problems are visible in the log."""
    stamp = time.strftime("%H:%M:%S") + f".{int(time.time() * 1000) % 1000:03d}"
    extra = "" if elapsed_ms is None else f"  ({elapsed_ms:.0f} ms)"
    return f"{stamp} {direction} {data!r}{extra}"


class SerialTransport:
    """The real laser on a serial port (usually a USB-serial adapter).

    transact(command) sends one command and returns the cleaned reply text. The laser
    doesn't mark the end of a reply, so a reply counts as complete once the line has been
    quiet for idle_gap seconds (50 ms; bench replies come 70-100 ms after the command and
    arrive in one piece)."""

    def __init__(self, port: str, baud: int = DEFAULT_BAUD,
                 timeout: float = 1.0, idle_gap: float = 0.05, trace=None):
        import serial    # imported here so the simulator and tests work without pyserial

        # Exclusive: a second program (another GUI, a bench script, picocom) gets "port busy"
        # instead of mixing its commands with ours. POSIX only; Windows ports are always
        # exclusive.
        extra = {"exclusive": True} if os.name == "posix" else {}
        self.ser = serial.Serial(port, baud, bytesize=8, parity="N", stopbits=1,
                                 timeout=0, xonxoff=False, rtscts=False, **extra)
        self.timeout = timeout
        self.idle_gap = idle_gap
        self.name = port
        self.trace = trace    # callable(str) that writes the serial trace, or None

    def transact(self, command: str) -> str:
        ser = self.ser
        # Anything already waiting wasn't asked for (e.g. a power-up message): log, discard.
        stale = ser.read(ser.in_waiting) if ser.in_waiting else b""
        if stale and self.trace:
            self.trace(trace_line("UNSOLICITED", stale))
        out = (command + EOL).encode("ascii")
        if self.trace:
            self.trace(trace_line("TX", out))
        ser.write(out)

        buf = bytearray()
        start = last_byte = time.monotonic()
        while True:
            waiting = ser.in_waiting
            now = time.monotonic()
            if waiting:
                buf += ser.read(waiting)
                last_byte = now
            elif buf and now - last_byte > self.idle_gap:
                break    # the reply has ended
            elif now - start > self.timeout:
                break    # no reply at all
            time.sleep(0.002)
        if self.trace:
            self.trace(trace_line("RX", bytes(buf), (time.monotonic() - start) * 1000))
        if not buf:
            raise LinkError(f"no reply to {command!r}")
        return clean_reply(buf.decode("ascii", errors="replace"), command)

    def close(self) -> None:
        self.ser.close()


def probe_port(port: str, baud: int = DEFAULT_BAUD, timeout: float = 0.6) -> str | None:
    """Ask one serial port 'GV' and return the version text if an FCD488 answers, else None.

    Used by "Find laser", which runs this on every USB-serial port, so it is careful with
    whatever else might be plugged in: it sends nothing but GV, keeps DTR/RTS low where the
    OS allows (opening a port can still reset some devices, e.g. an Arduino), opens the port
    exclusively and closes it again."""
    import serial
    ser = serial.Serial()
    ser.port, ser.baudrate, ser.timeout = port, baud, 0
    ser.dtr, ser.rts = False, False
    if os.name == "posix":
        ser.exclusive = True
    try:
        ser.open()
    except (serial.SerialException, OSError, ValueError):
        return None    # busy, gone, or no permission
    try:
        ser.reset_input_buffer()
        ser.write(b"GV" + EOL.encode())
        buf = bytearray()
        start = last_byte = time.monotonic()
        while time.monotonic() - start < timeout:
            waiting = ser.in_waiting
            if waiting:
                buf += ser.read(waiting)
                last_byte = time.monotonic()
            elif buf and time.monotonic() - last_byte > 0.05:
                break
            time.sleep(0.005)
        reply = clean_reply(buf.decode("ascii", errors="replace"), "GV")
        return reply if is_fcd488_version(reply) else None
    except (serial.SerialException, OSError):
        return None
    finally:
        ser.close()


# ==========================================================================================
# The driver
# ==========================================================================================

@dataclass
class LaserInfo:
    """What the GUI knows about the connected laser, read at connect (FCD488.init_session)
    and kept up to date from the status reads."""
    version: str = "?"              # GV, e.g. "Ver 2.21"
    op_hours: str = "?"             # GOH, e.g. "26 Hours 30 Min 16 Sec "
    cur_limit: float = 850.0        # GCL, mA. Bench: 850 on both lasers; the manual says 950.
    pwr_limit: float = PWR_MAX_MW   # GPL, mW, capped at PWR_MAX_MW
    mode: str = "P"                 # "P" power mode or "I" current mode (GM)
    identified: bool = False        # GV answered like an FCD488 ("Ver x.xx")
    pwr_setpoint: float = 0.0       # GPS, mW
    cur_setpoint: float = 0.0       # GCS, mA
    ld_temp_sp: float | None = None    # GLTS, °C
    wgp_temp_sp: float | None = None   # GWTS, °C: the stored value; see QSP for the live one


# read_status() gives up once this many status commands in a row get no reply at all, so
# a dead link costs 2 timeouts per status read and not one for each of its 13 commands.
STATUS_SILENT_LIMIT = 2


class FCD488:
    """The laser's commands as Python methods. Not thread safe: use it from one thread
    (the GUI's worker thread owns it)."""

    def __init__(self, transport):
        self.transport = transport    # SerialTransport, or SimTransport for the simulator

    # ---- basic exchanges -------------------------------------------------------------

    def raw(self, command: str) -> str:
        """Send any command and return the reply text (used by the console)."""
        return self.transport.transact(command)

    def read_number(self, command: str) -> float:
        """Send a read command (e.g. GC) and return the number in the reply."""
        return parse_number(self.transport.transact(command))

    def _control(self, command: str) -> None:
        """Send a control command (LON, LOFF, SM ...) and insist on "OK"."""
        reply = self.transport.transact(command)
        check_error(reply)
        if not is_ok(reply):
            # Not the warm-up refusal: that is an "ERROR: ..." reply, raised above.
            raise LinkError(f"{command!r} not acknowledged (reply {reply!r})")

    # ---- connecting ------------------------------------------------------------------

    def init_session(self, require_identity: bool = False) -> LaserInfo:
        """Identify the laser and read its configuration.

        GV goes first, so an unknown device gets nothing else if require_identity is set
        (auto-connect uses that: NotAnFCD488 is raised unless GV answers like an FCD488).
        Then echo is turned off (it already is by default) and the static values are read.
        Nothing here turns the laser on or changes a setpoint."""
        info = LaserInfo()
        info.version = self.transport.transact("GV") or "?"
        info.identified = is_fcd488_version(info.version)
        if require_identity and not info.identified:
            raise NotAnFCD488(f"the device answered {info.version!r} to GV, not like an FCD488")
        try:
            self.transport.transact("SE OFF")
        except LinkError:
            pass
        # Bench: GOH counts only the time the laser is on (from LASER ON to LASER OFF), not
        # the time the controller is powered. OT? answers the same.
        info.op_hours = self.transport.transact("GOH") or "?"
        for attr, command in (("cur_limit", "GCL"), ("pwr_limit", "GPL"),
                              ("pwr_setpoint", "GPS"), ("cur_setpoint", "GCS"),
                              ("ld_temp_sp", "GLTS"), ("wgp_temp_sp", "GWTS")):
            try:
                setattr(info, attr, self.read_number(command))
            except (LaserError, LinkError):
                pass    # keep the default
        info.pwr_limit = min(info.pwr_limit, PWR_MAX_MW)
        mode, _ = parse_mode(self.transport.transact("GM"))
        info.mode = mode or "P"
        return info

    # ---- polling ---------------------------------------------------------------------

    def read_current(self) -> float:
        """Diode current in mA (GC). Bench: shown to 0.1 mA but moves in ~0.25 mA steps; reads
        0.0-0.2 mA with the laser off."""
        return self.read_number("GC")

    def read_power(self) -> float:
        """Output power in mW (GP). Bench: 0.1 mW resolution (21.9 / 22.0 at 22 mW). During
        the start-up sequence it follows each stage's setpoint (8, 18, 3 mW)."""
        return self.read_number("GP")

    def read_status(self) -> dict:
        """Everything the GUI shows apart from current and power, read every few seconds.

        Keys: base_temp, ld_temp, wgp_temp (°C), ld_tec, wgp_tec (mA), ld_temp_sp,
        wgp_temp_sp (°C), alarms (list), mode and mode_value (from GM), the raw QUERY, GS
        and QSP replies (query_raw, gs_raw, qsp_raw, logged to the CSV), and decoded from
        them: gs, warmup_done, qsp, wgp_target (the live waveguide setpoint, °C) and
        laser_enabled (whether the laser is switched on, see laser_enabled()).

        A value that couldn't be read is None, alarms included: one missing or odd reply
        must not cost the rest of the status (the GUI says so when the alarms weren't
        read). LinkError is raised only when the laser has stopped answering altogether
        (STATUS_SILENT_LIMIT commands in a row with no reply)."""
        status: dict = {}
        silent: list[str] = []    # the latest commands in a row that got no reply

        def ask(command: str) -> str | None:
            """The reply to one command, or None if the laser stayed silent."""
            try:
                reply = self.transport.transact(command)
            except LinkError:
                silent.append(command)
                if len(silent) >= STATUS_SILENT_LIMIT:
                    raise LinkError(f"no reply to {', '.join(silent)}") from None
                return None
            silent.clear()
            return reply

        def parsed(parse, reply: str | None):
            """parse(reply), or None if there was no reply or it couldn't be understood."""
            if reply is None:
                return None
            try:
                return parse(reply)
            except (LaserError, LinkError):
                return None

        # Bench resolutions: GBT moves in ~0.53 °C steps (a coarse sensor); GLT and GWT in
        # 0.01 °C. With the laser off the TECs are idle (0 mA) and every temperature sits at
        # room temperature, far from its setpoint: the TECs only start at LASER ON.
        # The setpoints are re-read too, because the laser changes GWTS itself: 44.24 °C cold,
        # 45.86 °C after a warm-up (laser 1). It keeps the tuned value while the controller
        # stays powered, and goes back to the stored one after a power cycle.
        for key, command in (("base_temp", "GBT"), ("ld_temp", "GLT"),
                             ("wgp_temp", "GWT"), ("ld_tec", "GLTC"),
                             ("wgp_tec", "GWTC"), ("ld_temp_sp", "GLTS"),
                             ("wgp_temp_sp", "GWTS")):
            status[key] = parsed(parse_number, ask(command))
        status["alarms"] = parsed(parse_alarms, ask("GA"))
        # The mode is re-read because GM changes by itself. Bench, laser 1: after each power-up
        # it answered "MODE: I 469.20 mA" with the laser off; after LASER ON, with no SET_MODE
        # sent, it held constant power and answered "MODE: P 22.00 mW".
        status["mode"], status["mode_value"] = parsed(parse_mode, ask("GM")) or (None, None)
        for key, command in (("query_raw", "QUERY"), ("gs_raw", "GS"), ("qsp_raw", "QSP")):
            status[key] = ask(command)
        status["gs"] = parse_gs(status["gs_raw"]) if status["gs_raw"] else None
        status["warmup_done"] = warmup_done(status["gs"])
        status["qsp"] = parse_qsp(status["qsp_raw"]) if status["qsp_raw"] else None
        status["wgp_target"] = status["qsp"]["wgp_target_c"] if status["qsp"] else None
        status["laser_enabled"] = laser_enabled(status["qsp"], status["gs"])
        return status

    # ---- control ---------------------------------------------------------------------

    def laser_on(self) -> None:
        """LASER ON (LON). What follows, from the bench (2026-12-14, two lasers):
        - The TECs start: the diode reaches its setpoint in ~7 s, the waveguide heats from
          room temperature to its stored setpoint in ~10-12 s (its TEC near 990 mA).
        - Emission starts ~23 s after LON. The laser then searches for the best waveguide
          temperature in three passes, holding the output at 8, 18 and 3 mW in turn, with the
          output dropping to 0 between passes. The current peaks near the current limit
          (858 mA seen) at the start of a pass, then falls as the conversion improves.
        - Then it goes to the power setpoint (22 mW) and reports warm-up done (GS run code 5).
          From cold this takes about 85 s.
        - A warm restart (LASER OFF, controller left powered) is done in 4-6 s: the waveguide
          keeps its tuned temperature and the search is skipped."""
        self._control("LON")

    def laser_off(self) -> None:
        """LASER OFF (LOFF)."""
        self._control("LOFF")

    def set_mode(self, mode: str, value: float) -> None:
        """SET_MODE: "P" with a power in mW, or "I" with a current in mA.

        Bench: setpoints with two decimals are accepted and stored ("SM P 21.95":
        QSP then reads 3595 counts, 22 mW reads 3603), though GPS shows one decimal. SM is
        refused during warm-up (LaserError). In current mode the diode runs a little under
        the setpoint (264.0 mA at 268)."""
        if mode not in ("P", "I"):
            raise ValueError(mode)
        self._control(f"SM {mode} {value:g}")
