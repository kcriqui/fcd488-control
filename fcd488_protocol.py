"""Serial protocol, reply parsing and a simulated laser for the JDSU FCD488.

Based on the FCD488 User's Manual (JDSU 21097631 Rev 001) plus bench notes
in ../commands.txt. No Qt imports here so it can be tested on its own.

Protocol summary (from the manual):
  * RS-232, 8N1, no flow control, 9600/19200/38400 baud (default 19200).
  * Plain ASCII commands, long or short form (GET_CUR == GC).
  * Replies are text after a '>' prompt and usually carry units: ">501.2 mA".
  * Errors: VALUE_RANGE, SYNTAX, NO_PWD, INTERNAL_ERROR.
  * During warm-up "active" commands (anything that changes state) are ignored.
"""

from __future__ import annotations

import math
import os
import random
import re
import threading
import time
from dataclasses import dataclass, field

# Line ending sent after each command. HyperTerminal (which the manual uses)
# sends a bare CR. If the real laser wants CR+LF, change it here.
EOL = "\r"

BAUD_RATES = (9600, 19200, 38400)
DEFAULT_BAUD = 19200

ERROR_TOKENS = ("VALUE_RANGE", "SYNTAX", "NO_PWD", "INTERNAL_ERROR", "ERROR")

# Commands that change laser state; the console refuses service-mode logins.
BLOCKED_COMMANDS = ("PWD",)

_NUMBER = re.compile(r"[-+]?\d+(?:\.\d+)?")


class LaserError(Exception):
    """The laser answered with an error token."""


class LinkError(Exception):
    """No (usable) reply from the laser."""


# --------------------------------------------------------------------------
# Reply parsing
# --------------------------------------------------------------------------

def clean_reply(raw: str, command: str = "") -> str:
    """Strip prompts, blank lines and an echoed command from a raw reply."""
    lines = []
    for line in raw.replace("\r", "\n").split("\n"):
        line = line.strip().lstrip(">").strip()
        if not line:
            continue
        if command and line.upper() == command.strip().upper():
            continue  # echo of what we sent
        lines.append(line)
    return "\n".join(lines)


def check_error(reply: str) -> None:
    upper = reply.upper()
    for token in ERROR_TOKENS:
        if token in upper:
            raise LaserError(reply)


def parse_number(reply: str) -> float:
    """First number in a reply such as '501.2 mA' or '-305.0 mA'."""
    check_error(reply)
    m = _NUMBER.search(reply)
    if not m:
        raise LinkError(f"no number in reply {reply!r}")
    return float(m.group())


def parse_mode(reply: str) -> tuple[str | None, float | None]:
    """Parse GET_MODE. Manual shows both 'MODE: I 500mA' and 'MODE_PWR'."""
    check_error(reply)
    upper = reply.upper()
    mode = None
    if re.search(r"\bMODE[:_\s]*(PWR|P)\b", upper):
        mode = "P"
    elif re.search(r"\bMODE[:_\s]*(CUR|I)\b", upper):
        mode = "I"
    m = _NUMBER.search(reply)
    return mode, (float(m.group()) if m else None)


# GET_STATUS (GS): 22 ';'-separated fields, decoded from a logged cold start on a real
# FCD488 (2026-12-14). Unnamed fields aren't understood yet.
GS_FIELDS = ("ld_temp_sp", "ld_temp", "wgp_temp_sp", "wgp_temp", "base_temp",
             "stage_pwr_sp", "power", "cur_sp", "current", "ld_tec", "wgp_tec",
             "raw12", "raw13", "raw14", "run_code", "startup_timer", "raw17", "raw18",
             "raw19", "cur_limit", "pwr_limit", "phase")
# Field 15 is the laser's run state (bench 2026-12-14; QUERY item 10 carries the same code):
#   0 warming up after LASER ON (and before the first LASER ON); went 0 -> 5 exactly when the
#     top rear LED stopped blinking red/green (confirmed by Kevin)
#   5 warmed up, power mode     2 running in current mode     1 stopped after LASER OFF
GS_WARMING_UP, GS_POWER_MODE, GS_CURRENT_MODE, GS_STOPPED = 0, 5, 2, 1


def parse_gs(reply: str) -> dict[str, float] | None:
    """Parse a GS reply into named fields, or None if it isn't one."""
    parts = reply.strip().split(";")
    if len(parts) != len(GS_FIELDS):
        return None
    try:
        return {name: float(v) for name, v in zip(GS_FIELDS, parts)}
    except ValueError:
        return None


def laser_ready(gs: dict | None) -> bool | None:
    """Whether the laser reports its warm-up done (True/False), or None if unknown.
    Only run code 0 means warming up; current mode (2) counts as warmed up."""
    if gs is None:
        return None
    return int(gs["run_code"]) != GS_WARMING_UP


# QSP ("query setpoints"), decoded on the bench 2026-12-14 (laser 2):
#   (qsp) ld_sp;wgp_target;raw3;pwr_full_scale;status;cur_sp;pwr_sp#  (wsaon|wsaoff)#  (winfoff)#
# wgp_target is the waveguide TEC target as the laser moves it (warm-up search, per-power
# feed-forward, a 0.03 °C dither while stable); GWTS only shows the stored value. Fitted against
# GWT over 133 steady readings: °C = 0.009994 * count + 8.958 (residual sd 0.008 °C).
# cur_sp is 4.096 counts/mA, pwr_sp 163.8 counts/mW. wsaoff: the waveguide target is slewing.
QSP_FIELDS = ("ld_sp_raw", "wgp_target_raw", "raw3", "pwr_full_scale", "status",
              "cur_sp_raw", "pwr_sp_raw")
WGP_COUNTS_SLOPE_C, WGP_COUNTS_OFFSET_C = 0.009994, 8.958


def parse_qsp(reply: str) -> dict | None:
    """Parse a QSP reply, or None if it isn't one. Adds wgp_target_c (°C) and wsa (bool)."""
    out: dict = {}
    for part in reply.replace("\r", "\n").split("\n"):
        part = part.strip().rstrip("#").strip()
        if part.startswith("(qsp)"):
            values = [v.strip() for v in part[5:].split(";")]
            if len(values) != len(QSP_FIELDS):
                return None
            try:
                out.update({k: int(v) for k, v in zip(QSP_FIELDS, values)})
            except ValueError:
                return None
        elif part in ("(wsaon)", "(wsaoff)"):
            out["wsa"] = part == "(wsaon)"
    if "wgp_target_raw" not in out:
        return None
    out["wgp_target_c"] = round(WGP_COUNTS_SLOPE_C * out["wgp_target_raw"] + WGP_COUNTS_OFFSET_C, 2)
    return out


def parse_alarms(reply: str) -> list[str]:
    """GET_ALARM returns e.g. 'CUR; INTERLOCK'. Empty/NONE/OK means no alarms."""
    check_error(reply)
    items = [a.strip().upper() for a in re.split(r"[;,\n]", reply)]
    return [a for a in items if a and a not in ("NONE", "OK", "NO ALARM", "NO_ALARM")]


def is_ok(reply: str) -> bool:
    return reply.strip().upper().startswith("OK")


# --------------------------------------------------------------------------
# Alarm catalog
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class AlarmInfo:
    code: str
    severity: str     # "critical" (can shut the laser down) or "fault"
    title: str
    detail: str
    verified: bool    # True if the manual shows this exact alarm text

# The manual only shows "CUR" and "INTERLOCK" as GET_ALARM text. The base-plate
# and -5 V names are guesses, so they are matched loosely.
_ALARM_CATALOG = (
    (r"INTERLOCK|ILK", "fault", "Interlock open",
     "HD15 pins 1 and 3 are not connected. The laser will not emit until the "
     "interlock loop is closed.", True),
    (r"BASE|PLATE|\bBP\b|\bBT\b", "critical", "Base-plate over temperature",
     "The laser head is too hot and will shut itself down if this lasts more than "
     "2 minutes. The heat sink must dissipate 7 W and keep the head below 45 °C "
     "(no thermal grease, 0.5 N·m mounting torque).", False),
    (r"5\s*V|NEG|VEE", "critical", "-5 V supply fault",
     "The internal -5 V rail is out of range, usually because the 5 V input is "
     "outside 4.5-5.5 V or can't deliver 4 A. Checked even during warm-up.", False),
    (r"^CUR", "fault", "Diode current at limit",
     "The pump diode is at its current limit and can't reach the power setpoint. "
     "Manual's causes: aged pump diode or misalignment (RMA), mounting stress "
     "(remount flat at 0.5 N·m), or a dirty output window.", True),
)


def describe_alarm(code: str) -> AlarmInfo:
    for pattern, severity, title, detail, verified in _ALARM_CATALOG:
        if re.search(pattern, code, re.I):
            return AlarmInfo(code, severity, title, detail, verified)
    return AlarmInfo(code, "fault", f"Undocumented alarm '{code}'",
                     "Not described in the manual. Note what the laser was doing and "
                     "try HELP or GET_STATUS in the console.", False)


# --------------------------------------------------------------------------
# Warnings computed from readings (not reported by the laser itself)
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class HealthWarning:
    key: str
    title: str
    detail: str


class HealthMonitor:
    """Turns readings into warnings, each requiring the condition to persist."""

    BASE_WARN_C = 40.0          # laser alarm/limit is 45 °C
    TEMP_TOL_C = 0.5
    TEMP_HOLD_S = 10.0
    TEMP_WARMUP_S = 60.0        # after LASER_ON the TECs need ~10-25 s to reach setpoint
    POWER_TOL_FRAC = 0.03
    POWER_TOL_MIN_MW = 0.3
    POWER_HOLD_S = 5.0

    def __init__(self):
        self._since: dict[str, float] = {}
        self._active: dict[str, HealthWarning] = {}
        self._on_since: float | None = None

    @property
    def active(self) -> list[HealthWarning]:
        return [self._active[k] for k in sorted(self._active)]

    def reset(self) -> None:
        self._since.clear()
        self._active.clear()
        self._on_since = None

    def _set(self, key: str, condition: bool, now: float, hold: float,
             title: str, detail: str) -> None:
        if not condition:
            self._since.pop(key, None)
            self._active.pop(key, None)
            return
        start = self._since.setdefault(key, now)
        if now - start >= hold:
            self._active[key] = HealthWarning(key, title, detail)

    def update_sample(self, now: float, power: float, mode: str,
                      pwr_setpoint: float, emitting: bool) -> None:
        tol = max(self.POWER_TOL_FRAC * pwr_setpoint, self.POWER_TOL_MIN_MW)
        off = emitting and mode == "P" and pwr_setpoint > 0 and abs(power - pwr_setpoint) > tol
        self._set("power", off, now, self.POWER_HOLD_S, "Power not in spec",
                  f"Output {power:.2f} mW vs setpoint {pwr_setpoint:g} mW for more than "
                  f"{self.POWER_HOLD_S:g} s (tolerance ±{tol:.2f} mW).")

    def update_status(self, now: float, status: dict,
                      ld_sp: float | None, wgp_sp: float | None,
                      laser_on: bool = True) -> None:
        """laser_on: the TECs only regulate after LASER_ON (seen on the bench 2026-12-14);
        while the laser is off they read 0 mA and sit at ambient, so the temperature
        warnings are skipped then, and for TEMP_WARMUP_S after it turns on."""
        if not laser_on:
            self._on_since = None
        elif self._on_since is None:
            self._on_since = now
        regulating = laser_on and now - self._on_since >= self.TEMP_WARMUP_S
        base = status.get("base_temp")
        self._set("base", base is not None and base >= self.BASE_WARN_C, now, 0.0,
                  "Base plate running hot",
                  f"Base plate at {base} °C; the laser alarms and later shuts down near "
                  "45 °C. Check the heat sink and airflow.")
        for key, name, value, sp in (("ld_temp", "Diode", status.get("ld_temp"), ld_sp),
                                     ("wgp_temp", "Waveguide", status.get("wgp_temp"), wgp_sp)):
            drift = (regulating and value is not None and sp is not None
                     and abs(value - sp) > self.TEMP_TOL_C)
            self._set(key, drift, now, self.TEMP_HOLD_S, f"{name} temperature off setpoint",
                      f"{name} at {value} °C vs setpoint {sp} °C (> ±{self.TEMP_TOL_C:g} °C); "
                      "the TEC may be saturating. Check heat-sinking.")


# --------------------------------------------------------------------------
# Startup / stability tracking (computed; the laser's own "in spec" status
# lives in QUERY and is not verified yet)
# --------------------------------------------------------------------------

@dataclass
class StabilityCriteria:
    """Thresholds for calling the laser 'Stable'. Placeholders until tuned on a cold start."""
    window_s: float = 30.0              # all checks must hold over this long
    power_band_pct: float = 1.0         # every sample within ±this % of setpoint (power mode)
    power_noise_pct: float = 0.5        # RMS / mean over the window
    current_slope_ma_min: float = 0.0   # max |trend| of diode current; 0 = not checked
    min_output_mw: float = 0.5          # below this the laser counts as not emitting
    exit_factor: float = 2.0            # once stable, thresholds loosen by this factor


OFF, RAMPING, SETTLING, STABLE, ALARM = "Off", "Ramping", "Settling", "Stable", "Alarm"


class StabilityTracker:
    """Classifies the laser as Off / Ramping / Settling / Stable / Alarm from readings."""

    def __init__(self, criteria: StabilityCriteria | None = None):
        self.criteria = criteria or StabilityCriteria()
        self.reset()

    def reset(self) -> None:
        self.samples: list[tuple[float, float, float]] = []   # (t, current, power)
        self.state = OFF
        self.reasons: list[str] = []
        self.output_since: float | None = None   # first sample with output after Off
        self.hold_start: float | None = None     # data collection restarts after an alarm
        self.stable_since: float | None = None
        self.time_to_stable: float | None = None
        self._alarms: list[str] = []

    def update_status(self, status: dict, ld_sp: float | None, wgp_sp: float | None) -> None:
        # Only the alarms count. Temperatures are deliberately not part of Stable (Kevin,
        # 2026-12-14): the laser is stable when its output is, and it retunes the waveguide
        # setpoint itself while running.
        self._alarms = list(status.get("alarms", []))

    def update_sample(self, now: float, current: float, power: float,
                      mode: str, pwr_setpoint: float) -> str:
        """Add a reading; returns the new state."""
        c = self.criteria
        if power < c.min_output_mw:
            self.samples.clear()
            self.output_since = self.stable_since = self.time_to_stable = None
            self._set(ALARM if self._alarms else OFF,
                      ["no output (off, warming up or interlocked)"])
            return self.state
        if self.output_since is None:
            self.output_since = self.hold_start = now
        self.samples.append((now, current, power))
        while self.samples and self.samples[0][0] < now - c.window_s:
            self.samples.pop(0)

        if self._alarms:
            self.samples = [self.samples[-1]]      # require a fresh hold once it clears
            self.hold_start = now
            self._set(ALARM, [f"alarm: {', '.join(self._alarms)}"])
            return self.state

        loosen = c.exit_factor if self.state == STABLE else 1.0
        reasons = []
        powers = [p for _, _, p in self.samples]
        mean = sum(powers) / len(powers)
        if mode == "P" and pwr_setpoint > 0:
            band = c.power_band_pct * loosen / 100 * pwr_setpoint
            if abs(power - pwr_setpoint) > 10 * band and power < pwr_setpoint:
                self._set(RAMPING, [f"power {power:.2f} of {pwr_setpoint:g} mW"])
                return self.state
            worst = max(abs(p - pwr_setpoint) for p in powers)
            if worst > band:
                reasons.append(f"power off setpoint by up to {100 * worst / pwr_setpoint:.1f}% "
                               f"(limit ±{c.power_band_pct * loosen:g}%)")
        rms = (sum((p - mean) ** 2 for p in powers) / len(powers)) ** 0.5
        noise = 100 * rms / mean
        if noise > c.power_noise_pct * loosen:
            reasons.append(f"power noise {noise:.2f}% RMS (limit {c.power_noise_pct * loosen:g}%)")
        if c.current_slope_ma_min > 0 and len(self.samples) >= 3:
            slope = self._current_slope_per_min()
            if abs(slope) > c.current_slope_ma_min * loosen:
                reasons.append(f"current drifting {slope:+.1f} mA/min")
        if now - self.hold_start < c.window_s and self.state != STABLE:
            reasons.append(f"collecting {c.window_s:g} s of data")

        if reasons:
            self._set(SETTLING, reasons)
        else:
            if self.state != STABLE:
                self.stable_since = now
                if self.time_to_stable is None:
                    self.time_to_stable = now - self.output_since
            self._set(STABLE, [])
        return self.state

    def _current_slope_per_min(self) -> float:
        ts = [t for t, _, _ in self.samples]
        cs = [i for _, i, _ in self.samples]
        n = len(ts)
        mt, mc = sum(ts) / n, sum(cs) / n
        var = sum((t - mt) ** 2 for t in ts)
        if var == 0:
            return 0.0
        return 60 * sum((t - mt) * (i - mc) for t, i in zip(ts, cs)) / var

    def _set(self, state: str, reasons: list[str]) -> None:
        if state != STABLE:
            self.stable_since = None
        self.state = state
        self.reasons = reasons


# --------------------------------------------------------------------------
# QUERY decoding (Table 10). Scaling and bit polarity are NOT verified on
# hardware; "ok/bad" bits are assumed 0 = ok, 1 = bad.
# --------------------------------------------------------------------------

# (bit, name, (text if 0, text if 1)); None = polarity not documented
_QUERY_IN = ((0, "Unit power on/off", None), (1, "Laser emission on/off", None),
             (2, "Feedback mode", None), (3, "Analog laser power enable", None),
             (4, "Shorting link", None), (5, "Interlock chain in", None),
             (6, "TEC shutdown", ("SHUTDOWN", "normal")))
_QUERY_OUT1 = ((0, "Internal fault", ("ok", "BAD")),
               (1, "Light/current mode", ("current", "light (power)")),
               (2, "Crowbar", ("off", "ON")),
               (3, "LED laser emission", ("lit", "dark")),
               (4, "LED laser in spec", ("lit", "dark")),
               (5, "LED thermal fault", ("LIT", "dark")),
               (6, "LED internal fault", ("LIT", "dark")),
               (7, "Interlock fault", ("ok", "BAD")))
_QUERY_OUT2 = ((4, "Laser diode current status", ("ok", "BAD")),
               (5, "Laser power status", ("ok", "BAD")))


def parse_query(reply: str) -> list[int]:
    check_error(reply)
    body = reply.replace("(query)", "").replace("#", "").strip()
    values = [int(v) for v in re.findall(r"[-+]?\d+", body)]
    if len(values) < 9:
        raise LinkError(f"QUERY reply has {len(values)} items, expected 13: {reply!r}")
    return values


def decode_query(reply: str) -> list[str]:
    v = parse_query(reply)

    def bits(value: int, table) -> list[str]:
        out = []
        for bit, name, words in table:
            b = (value >> bit) & 1
            out.append(f"    bit {bit} {name}: {b}" + (f" = {words[b]}" if words else ""))
        return out

    wgp_formula = 1.5 + (1.5 - v[5] / 1000) / 0.5
    lines = [
        f" 1 Diode temperature: {v[0]} (scaling not given; ÷100 = {v[0] / 100:.2f} °C?)",
        f" 2 WGP temperature: {v[1] / 100:.2f} °C",
        f" 3 Output power: {v[2] * 60 / 4096:.2f} mW",
        f" 4 Pump diode current: {v[3] * 0.0005 * 1000:.1f} mA",
        f" 5 Diode TEC drive: {v[4]} (scaling not given)",
        f" 6 WGP TEC drive: {v[5]} (manual formula gives {wgp_formula:.2f}; suspect)",
        f" 7 Digital input = {v[6]} (0b{v[6]:08b})", *bits(v[6], _QUERY_IN),
        f" 8 Digital output = {v[7]} (0b{v[7]:08b})", *bits(v[7], _QUERY_OUT1),
        f" 9 Digital output = {v[8]} (0b{v[8]:08b})", *bits(v[8], _QUERY_OUT2),
    ]
    if len(v) > 9:
        lines.append(f"10-13 (listed N/A): {'; '.join(map(str, v[9:]))}")
    return lines


# --------------------------------------------------------------------------
# Transports: something with transact(command) -> cleaned reply text
# --------------------------------------------------------------------------

def trace_line(direction: str, data, elapsed_ms: float | None = None) -> str:
    """One line of the raw serial trace: exact bytes, so framing problems are visible."""
    stamp = time.strftime("%H:%M:%S") + f".{int(time.time() * 1000) % 1000:03d}"
    extra = "" if elapsed_ms is None else f"  ({elapsed_ms:.0f} ms)"
    return f"{stamp} {direction} {data!r}{extra}"


class SerialTransport:
    """Real laser over a serial port (USB-serial adapter etc.)."""

    def __init__(self, port: str, baud: int = DEFAULT_BAUD,
                 timeout: float = 1.0, idle_gap: float = 0.05, trace=None):
        import serial  # imported here so the simulator works without pyserial

        # exclusive: a second program (another GUI, a bench script) gets "port busy" instead of
        # interleaving commands with ours. POSIX only; Windows ports are exclusive anyway.
        extra = {"exclusive": True} if os.name == "posix" else {}
        self.ser = serial.Serial(port, baud, bytesize=8, parity="N", stopbits=1,
                                 timeout=0, xonxoff=False, rtscts=False, **extra)
        self.timeout = timeout
        self.idle_gap = idle_gap
        self.name = port
        self.trace = trace   # callable(str) or None

    def transact(self, command: str) -> str:
        """Send one command and collect the reply until the line goes quiet."""
        ser = self.ser
        stale = ser.read(ser.in_waiting) if ser.in_waiting else b""
        if stale and self.trace:
            self.trace(trace_line("UNSOLICITED", stale))   # e.g. the power-up banner
        out = (command + EOL).encode("ascii")
        if self.trace:
            self.trace(trace_line("TX", out))
        ser.write(out)
        buf = bytearray()
        start = last = time.monotonic()
        while True:
            n = ser.in_waiting
            now = time.monotonic()
            if n:
                buf += ser.read(n)
                last = now
            elif buf and now - last > self.idle_gap:
                break
            elif now - start > self.timeout:
                break
            time.sleep(0.002)
        if self.trace:
            self.trace(trace_line("RX", bytes(buf), (time.monotonic() - start) * 1000))
        if not buf:
            raise LinkError(f"no reply to {command!r}")
        return clean_reply(buf.decode("ascii", errors="replace"), command)

    def close(self) -> None:
        self.ser.close()


class SimTransport:
    """In-process stand-in for the laser; replies are formatted like the manual."""

    name = "Simulator"

    def __init__(self, laser: "SimulatedFCD488 | None" = None, trace=None):
        self.laser = laser or SimulatedFCD488()
        self.trace = trace

    def transact(self, command: str) -> str:
        time.sleep(0.01)  # a little serial-ish latency
        if self.trace:
            self.trace(trace_line("TX", (command + EOL).encode("ascii")))
        raw = self.laser.handle(command)
        if self.trace:
            self.trace(trace_line("RX", raw.encode("ascii", errors="replace"), 10))
        return clean_reply(raw, command)

    def close(self) -> None:
        pass


# --------------------------------------------------------------------------
# High-level driver
# --------------------------------------------------------------------------

# Kevin 2026-12-14: the real power limit is 22 mW, although GPL reports 25 mW. On the bench
# `SM P 25` was answered `ERROR: VALUE_RANGE`, output stayed at 22 mW, yet GM then reported
# `MODE: P 25.00 mW`. So setpoints are capped here, whatever the laser reports.
PWR_MAX_MW = 22.0


FCD488_VERSION_RE = re.compile(r"^\s*Ver\s*\d+(\.\d+)?", re.IGNORECASE)   # "Ver 2.21"


def is_fcd488_version(reply: str) -> bool:
    """True if a GV reply looks like an FCD488's (both bench lasers: 'Ver 2.21')."""
    return bool(FCD488_VERSION_RE.match(reply or ""))


class NotAnFCD488(Exception):
    """The port answered, but not like an FCD488."""


def probe_port(port: str, baud: int = DEFAULT_BAUD, timeout: float = 0.6) -> str | None:
    """Ask one serial port 'GV' and return the version text if an FCD488 answers, else None.
    Sends nothing else; DTR/RTS stay low where the OS allows (opening a port can still
    reset some devices, e.g. Arduinos); opened exclusively and closed again."""
    import serial
    ser = serial.Serial()
    ser.port, ser.baudrate, ser.timeout = port, baud, 0
    ser.dtr, ser.rts = False, False
    if os.name == "posix":
        ser.exclusive = True
    try:
        ser.open()
    except (serial.SerialException, OSError, ValueError):
        return None
    try:
        ser.reset_input_buffer()
        ser.write(b"GV" + EOL.encode())
        buf = bytearray()
        start = last = time.monotonic()
        while time.monotonic() - start < timeout:
            n = ser.in_waiting
            if n:
                buf += ser.read(n)
                last = time.monotonic()
            elif buf and time.monotonic() - last > 0.05:
                break
            time.sleep(0.005)
        reply = clean_reply(buf.decode("ascii", errors="replace"), "GV")
        return reply if is_fcd488_version(reply) else None
    except (serial.SerialException, OSError):
        return None
    finally:
        ser.close()


@dataclass
class LaserInfo:
    version: str = "?"
    op_hours: str = "?"
    cur_limit: float = 850.0     # mA; manual says 950, bench notes say 850
    pwr_limit: float = 22.0      # mW; see PWR_MAX_MW
    mode: str = "P"
    identified: bool = False     # GV answered like an FCD488 ("Ver 2.21")
    pwr_setpoint: float = 0.0
    cur_setpoint: float = 0.0
    ld_temp_sp: float | None = None
    wgp_temp_sp: float | None = None


class FCD488:
    """Typed wrapper around the command set. Not thread safe; one owner thread."""

    def __init__(self, transport):
        self.t = transport

    # raw access (console)
    def raw(self, command: str) -> str:
        return self.t.transact(command)

    def _num(self, cmd: str) -> float:
        return parse_number(self.t.transact(cmd))

    def _active(self, cmd: str) -> None:
        reply = self.t.transact(cmd)
        check_error(reply)
        if not is_ok(reply):
            raise LinkError(f"{cmd!r} not acknowledged (reply {reply!r}); "
                            "the laser ignores control commands while warming up")

    # setup
    def init_session(self, require_identity: bool = False) -> LaserInfo:
        """Ask GV first, so an unknown device gets nothing else; then turn echo off and read
        the static configuration. require_identity: raise NotAnFCD488 unless GV answers like
        an FCD488 (used by auto-connect)."""
        info = LaserInfo()
        info.version = self.t.transact("GV") or "?"
        info.identified = is_fcd488_version(info.version)
        if require_identity and not info.identified:
            raise NotAnFCD488(f"the device answered {info.version!r} to GV, not like an FCD488")
        try:
            self.t.transact("SE OFF")
        except LinkError:
            pass
        info.op_hours = self.t.transact("GOH") or "?"
        for attr, cmd in (("cur_limit", "GCL"), ("pwr_limit", "GPL"),
                          ("pwr_setpoint", "GPS"), ("cur_setpoint", "GCS"),
                          ("ld_temp_sp", "GLTS"), ("wgp_temp_sp", "GWTS")):
            try:
                setattr(info, attr, self._num(cmd))
            except (LaserError, LinkError):
                pass
        info.pwr_limit = min(info.pwr_limit, PWR_MAX_MW)
        mode, _ = parse_mode(self.t.transact("GM"))
        info.mode = mode or "P"
        return info

    # fast readbacks
    def current(self) -> float:
        return self._num("GC")

    def power(self) -> float:
        return self._num("GP")

    # slow readbacks
    def status(self) -> dict:
        s = {}
        # The setpoints are re-read too: GWTS went from 44.24 °C (off) to 45.86 °C (running)
        # on the bench 2026-12-14, so the laser tunes the waveguide setpoint itself.
        for key, cmd in (("base_temp", "GBT"), ("ld_temp", "GLT"),
                         ("wgp_temp", "GWT"), ("ld_tec", "GLTC"),
                         ("wgp_tec", "GWTC"), ("ld_temp_sp", "GLTS"),
                         ("wgp_temp_sp", "GWTS")):
            try:
                s[key] = self._num(cmd)
            except (LaserError, LinkError):
                s[key] = None
        s["alarms"] = parse_alarms(self.t.transact("GA"))
        # Bench 2026-12-14: GM says "MODE: I 469.20 mA" while the laser is off but
        # "MODE: P 22.00 mW" once it is running, so the mode is re-read with the status.
        try:
            s["mode"], s["mode_value"] = parse_mode(self.t.transact("GM"))
        except (LaserError, LinkError):
            s["mode"], s["mode_value"] = None, None
        # Raw replies, logged (serial trace and CSV) to find which bits follow the rear LEDs
        # while the laser settles (top LED blinks red/green). Not decoded into the state yet.
        for key, cmd in (("query_raw", "QUERY"), ("gs_raw", "GS"), ("qsp_raw", "QSP")):
            try:
                s[key] = self.t.transact(cmd)
            except (LaserError, LinkError):
                s[key] = None
        s["gs"] = parse_gs(s["gs_raw"]) if s["gs_raw"] else None
        s["ready"] = laser_ready(s["gs"])
        s["qsp"] = parse_qsp(s["qsp_raw"]) if s["qsp_raw"] else None
        s["wgp_target"] = s["qsp"]["wgp_target_c"] if s["qsp"] else None
        return s

    # control
    def laser_on(self) -> None:
        self._active("LON")

    def laser_off(self) -> None:
        self._active("LOFF")

    def set_mode(self, mode: str, value: float) -> None:
        if mode not in ("P", "I"):
            raise ValueError(mode)
        self._active(f"SM {mode} {value:g}")


# --------------------------------------------------------------------------
# Simulated laser
# --------------------------------------------------------------------------

# Long name -> short name, from the manual / HELP listing.
_ALIASES = {
    "GET_ALARM": "GA", "GET_BASE_TEMP": "GBT", "SET_BAUD": "SB", "GET_BAUD": "GB",
    "SET_CUR": "SC", "GET_CUR": "GC", "GET_CUR_SP": "GCS", "GET_CUR_LIM": "GCL",
    "SET_ECHO": "SE", "GET_ECHO": "GE", "HELP": "H", "?": "H",
    "LASER_ON": "LON", "LASER_OFF": "LOFF", "GET_LD_MPD": "GLM",
    "GET_LD_TEC_CUR": "GLTC", "GET_LD_TEMP": "GLT", "GET_LD_TEMP_SP": "GLTS",
    "SET_MODE": "SM", "GET_MODE": "GM", "GET_OP_HOUR": "GOH", "SET_PWR": "SP",
    "GET_PWR": "GP", "GET_PWR_SP": "GPS", "GET_PWR_LIM": "GPL",
    "GET_STATUS": "GS", "GET_VERSION": "GV", "GET_WGP_TEC_CUR": "GWTC",
    "GET_WGP_TEMP": "GWT", "GET_WGP_TEMP_SP": "GWTS",
}

_ACTIVE = {"SB", "SC", "SE", "LON", "LOFF", "SM", "SP"}


@dataclass
class SimulatedFCD488:
    """Rough physical model: SHG power ~ k * (I - Ith)^2 with a power servo."""

    warmup_s: float = 8.0
    threshold_ma: float = 300.0
    k: float = 20.0 / 250.0 ** 2          # 20 mW at 550 mA
    cur_lim: float = 850.0
    pwr_lim: float = 25.0
    echo: bool = True
    baud: int = DEFAULT_BAUD
    mode: str = "P"
    pwr_sp: float = 20.0
    cur_sp: float = 500.0
    on: bool = False
    interlock_closed: bool = True
    base_temp_alarm: bool = False     # reports 46 °C + alarm; shuts down after 2 min
    base_temp_c: float = 31.5
    neg5v_alarm: bool = False
    weak_diode: bool = False          # ~15% efficiency: 20 mW unreachable
    op_seconds: float = 2000 * 3600 + 20 * 60
    _t0: float = field(default_factory=time.monotonic)
    _last: float = field(default_factory=time.monotonic)
    _current: float = 0.0
    _base_alarm_since: float | None = None
    startup_tau_s: float = 20.0       # crystal reaching phase-match temperature
    _emit_since: float | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    # -- model -------------------------------------------------------------
    def warming_up(self) -> bool:
        return time.monotonic() - self._t0 < self.warmup_s

    def _efficiency(self) -> float:
        # SHG efficiency is low until the waveguide reaches its phase-match temperature.
        if self._emit_since is None:
            return 0.25
        return 1 - 0.75 * math.exp(-(time.monotonic() - self._emit_since) / self.startup_tau_s)

    def _k(self) -> float:
        return self.k * (0.15 if self.weak_diode else 1.0) * self._efficiency()

    def _wgp_temp(self) -> float:
        if self._emit_since is None:
            return 31.06
        return 31.06 + 0.4 * math.exp(-(time.monotonic() - self._emit_since) / self.startup_tau_s)

    def _target_current(self) -> float:
        if not self.on or not self.interlock_closed or self.warming_up():
            return 0.0
        if self.mode == "I":
            return min(self.cur_sp, 0.95 * self.cur_lim)
        need = self.threshold_ma + math.sqrt(max(self.pwr_sp, 0.0) / self._k())
        return min(need, self.cur_lim)

    def _step(self) -> None:
        now = time.monotonic()
        dt = now - self._last
        self._last = now
        if self.base_temp_alarm:
            if self._base_alarm_since is None:
                self._base_alarm_since = now
            elif now - self._base_alarm_since > 120:
                self.on = False   # manual: base-plate alarm > 2 min shuts the laser down
        else:
            self._base_alarm_since = None
        drive = self.on and self.interlock_closed and not self.warming_up()
        if drive and self._emit_since is None:
            self._emit_since = now
        elif not drive:
            self._emit_since = None
        target = self._target_current()
        tau = 0.6  # s, servo/thermal settling
        self._current += (target - self._current) * (1 - math.exp(-dt / tau))
        if self.on and self._current > 1:
            self.op_seconds += dt

    def _power(self) -> float:
        over = max(self._current - self.threshold_ma, 0.0)
        p = self._k() * over ** 2
        if p > 0:
            p *= 1 + random.gauss(0, 0.003)
        return min(p, self.pwr_lim * 1.1)

    def _measured_current(self) -> float:
        if self._current <= 1:
            return 0.0
        # current reading wanders a few mA even when the laser is stable
        wander = 4 * math.sin(time.monotonic() * 2 * math.pi / 7) if self.mode == "P" else 0
        return max(self._current + wander + random.gauss(0, 1.5), 0.0)

    def _alarms(self) -> list[str]:
        a = []
        if not self.interlock_closed:
            a.append("INTERLOCK")
        if self.base_temp_alarm:
            a.append("BASE_TEMP")   # real alarm text unknown
        if self.neg5v_alarm:
            a.append("-5V")         # real alarm text unknown
        if self._at_current_limit():
            a.append("CUR")
        return a

    def _at_current_limit(self) -> bool:
        return self.on and self.mode == "P" and self._current >= self.cur_lim - 0.5

    def _run_code(self, ready: bool) -> int:
        if self._emit_since is None:
            return GS_WARMING_UP if self.on else GS_STOPPED
        if self.mode == "I":
            return GS_CURRENT_MODE
        return GS_POWER_MODE if ready else GS_WARMING_UP

    def _gs(self) -> str:
        """GET_STATUS laid out like the real laser's 22 fields (2026-12-14). The ready flag
        (field 15) becomes 5 once the output has settled after LASER ON."""
        since = None if self._emit_since is None else time.monotonic() - self._emit_since
        ready = since is not None and since >= 1.5 * self.startup_tau_s
        timer = 360 if ready else (0 if since is None else int(since / 2))
        phase = 8 if not self.on else (10 if ready else 11)
        load = self._current / 550.0
        f = [20.0, 20.0, 31.06, self._wgp_temp(),
             46.0 if self.base_temp_alarm else self.base_temp_c,
             self.pwr_sp, self._power(), self.cur_sp, self._measured_current(),
             -150 - 200 * load if self._current > 1 else 0.0, 305.0 if self.on else 0.0,
             0, 0, 0, self._run_code(ready), timer, 1, 0, 0, self.cur_lim, self.pwr_lim, phase]
        return ";".join(f"{v:.2f}" if isinstance(v, float) else str(v) for v in f)

    def _qsp(self) -> str:
        """QUERY SETPOINTS laid out like the real laser's reply (2026-12-14)."""
        target = 31.06 - (0.021 * self._power() if self._current > 1 else 0.0)
        wgp = round((target - WGP_COUNTS_OFFSET_C) / WGP_COUNTS_SLOPE_C)
        status = 0x61 | (0x08 if self.on else 0) | (0x04 if self._current <= 1 else 0) \
            | (0x02 if self.on and self.mode == "P" else 0)
        return (f"(qsp) 1100;{wgp};3481;25;{status};{self.cur_sp * 4.096:.0f};"
                f"{self.pwr_sp * 163.8:.0f}#\r\n(wsaon)#\r\n(winfoff)#")

    def _query(self) -> str:
        """Bits laid out per Table 10, with ok = 0 / bad = 1."""
        emitting = self._current > 1
        p = self._power()
        in_spec = emitting and self.mode == "P" and abs(p - self.pwr_sp) < 0.03 * self.pwr_sp
        din = (1 | (emitting << 1) | ((self.mode == "P") << 2)
               | (self.interlock_closed << 5) | (1 << 6))
        dout1 = ((self.neg5v_alarm << 0) | ((self.mode == "P") << 1)
                 | ((not emitting) << 3) | ((not in_spec) << 4)
                 | ((not self.base_temp_alarm) << 5) | ((not self.neg5v_alarm) << 6)
                 | ((not self.interlock_closed) << 7))
        dout2 = (self._at_current_limit() << 4) | ((emitting and self.mode == "P"
                                                   and not in_spec) << 5)
        cur = self._current / 1000 / 0.0005
        pwr = p * 4096 / 60
        return f"(query) 2000;3106;{pwr:.0f};{cur:.0f};-34;39;{din};{dout1};{dout2};2;360;2;0#"

    # -- command handling --------------------------------------------------
    def handle(self, line: str) -> str:
        with self._lock:
            self._step()
            body = self._dispatch(line.strip())
        out = ""
        if self.echo:
            out += line.strip() + "\r\n"
        if body:
            out += body + "\r\n"
        return out + ">"

    def _dispatch(self, line: str) -> str:
        if not line:
            return ""
        parts = line.split()
        name = parts[0].upper()
        cmd = _ALIASES.get(name, name)
        args = parts[1:]
        if cmd in _ACTIVE and self.warming_up():
            return ""  # ignored during warm-up, per manual

        def num(i: int = 0) -> float:
            return float(args[i])

        try:
            if cmd == "GC":
                return f"{self._measured_current():.1f} mA"
            if cmd == "GP":
                return f"{self._power():.2f} mW"
            if cmd == "GCS":
                return f"{self.cur_sp:g} mA"
            if cmd == "GPS":
                return f"{self.pwr_sp:g} mW"
            if cmd == "GCL":
                return f"{self.cur_lim:.1f} mA"
            if cmd == "GPL":
                return f"{self.pwr_lim:g} mW"
            if cmd == "GBT":
                base = 46.0 if self.base_temp_alarm else self.base_temp_c
                return f"{base + random.gauss(0, 0.05):.1f} C"
            if cmd == "GLT":
                return f"{20 + random.gauss(0, 0.01):.2f} C"
            if cmd == "GLTS":
                return "20 C"
            if cmd == "GWT":
                return f"{self._wgp_temp() + random.gauss(0, 0.005):.2f} C"
            if cmd == "GWTS":
                return "31.06 C"
            if cmd == "GLTC":
                load = self._current / 550.0
                return f"{-150 - 200 * load + random.gauss(0, 2):.1f} mA"
            if cmd == "GWTC":
                return f"{305 + random.gauss(0, 2):.1f} mA"
            if cmd == "GA":
                return "; ".join(self._alarms())
            if cmd == "GV":
                return "Ver 0.80 (simulator)"
            if cmd == "GOH":
                s = int(self.op_seconds)
                return f"{s // 3600} Hours {s % 3600 // 60} Minutes {s % 60} Sec"
            if cmd == "GB":
                return str(self.baud)
            if cmd == "SB":
                if int(num()) not in BAUD_RATES:
                    return "VALUE_RANGE"
                self.baud = int(num())
                return "OK"
            if cmd == "GE":
                return "ON" if self.echo else "OFF"
            if cmd == "SE":
                if not args or args[0].upper() not in ("ON", "OFF"):
                    return "SYNTAX"
                self.echo = args[0].upper() == "ON"
                return "OK"
            if cmd == "GM":
                if self.mode == "P":
                    return f"MODE: P {self.pwr_sp:g}mW"
                return f"MODE: I {self.cur_sp:g}mA"
            if cmd == "SM":
                m = args[0].upper()
                v = num(1)
                if m == "P":
                    if not 0 <= v <= self.pwr_lim:
                        return "VALUE_RANGE"
                    self.mode, self.pwr_sp = "P", v
                elif m == "I":
                    if not 0 <= v <= 0.95 * self.cur_lim:
                        return "VALUE_RANGE"
                    self.mode, self.cur_sp = "I", v
                else:
                    return "SYNTAX"
                return "OK"
            if cmd == "SP":
                if not 0 <= num() <= self.pwr_lim:
                    return "VALUE_RANGE"
                self.pwr_sp = num()
                return "OK"
            if cmd == "SC":
                if not 0 <= num() <= 0.95 * self.cur_lim:
                    return "VALUE_RANGE"
                self.cur_sp = num()
                return "OK"
            if cmd == "LON":
                if not self.interlock_closed:
                    return "INTERNAL_ERROR"
                self.on = True
                return "OK"
            if cmd == "LOFF":
                self.on = False
                return "OK"
            if cmd == "H":
                return "\r\n".join(f"{k}({v})" for k, v in sorted(_ALIASES.items())
                                   if k != "?")
            if cmd == "QUERY":
                return self._query()
            if cmd == "GS":
                return self._gs()
            if cmd == "QSP":
                return self._qsp()
        except (IndexError, ValueError):
            return "SYNTAX"
        return "SYNTAX"
