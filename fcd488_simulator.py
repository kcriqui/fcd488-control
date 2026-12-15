"""A simulated FCD488, for developing and testing without hardware.

The GUI offers it with --simulator (and uses it for --selftest); the tests use it too.
SimTransport stands in for SerialTransport, and SimulatedFCD488.handle() answers commands
roughly the way a real laser does.

How it differs from a real laser (see FCD488.laser_on in fcd488_protocol.py for the real
start-up): the warm-up here is a simple wait (warmup_s) followed by a smooth rise in
conversion efficiency (startup_tau_s). The real laser instead searches for the waveguide
temperature in three passes at 8, 18 and 3 mW, with the output dropping to 0 between them,
and takes ~85 s from cold. Alarm texts other than INTERLOCK and CUR are guesses.
Replies use the manual's format (with a ">" prompt and echo on at start), which the real
laser doesn't, so the parsing is exercised for both.
"""

from __future__ import annotations

import math
import random
import threading
import time
from dataclasses import dataclass, field

from fcd488_protocol import (BAUD_RATES, DEFAULT_BAUD, EOL, RUN_CURRENT_MODE, RUN_POWER_MODE,
                             RUN_STOPPED, RUN_WARMING_UP, WGP_COUNTS_OFFSET_C,
                             WGP_COUNTS_SLOPE_C, clean_reply, trace_line)


class SimTransport:
    """Same interface as SerialTransport, but talks to a SimulatedFCD488 in-process."""

    name = "Simulator"

    def __init__(self, laser: "SimulatedFCD488 | None" = None, trace=None):
        self.laser = laser or SimulatedFCD488()
        self.trace = trace

    def transact(self, command: str) -> str:
        time.sleep(0.01)    # a little serial-like latency
        if self.trace:
            self.trace(trace_line("TX", (command + EOL).encode("ascii")))
        raw = self.laser.handle(command)
        if self.trace:
            self.trace(trace_line("RX", raw.encode("ascii", errors="replace"), 10))
        return clean_reply(raw, command)

    def close(self) -> None:
        pass


# Long command name -> short name, from the manual and the HELP list.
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

# Control commands refused during warm-up, with the real laser's reply to SM (bench). LOFF and
# SE are not among them: the real laser obeys them. (The real one also accepts LON; this simulator's
# warm-up runs from power-up, so it refuses LON until it is over.)
_REFUSED_IN_WARMUP = {"SB", "SC", "LON", "SM", "SP"}
_WARMUP_REFUSAL = "ERROR: Command ignored during warmup\r\nCommand failed"


@dataclass
class SimulatedFCD488:
    """A rough physical model: output power ~ k * (I - I_threshold)^2 (second-harmonic
    generation), with a power servo that adjusts the current to hold the setpoint.
    The flags below can be changed while it runs (the GUI's Simulator menu does)."""

    warmup_s: float = 8.0                  # control commands refused this long after start
    startup_tau_s: float = 20.0            # time constant of the conversion efficiency rise
    threshold_ma: float = 300.0
    k: float = 20.0 / 250.0 ** 2           # mW per mA²: 20 mW at 550 mA
    cur_lim: float = 850.0                 # as GCL reports on the bench lasers
    pwr_lim: float = 25.0                  # as GPL reports (the real limit is 22 mW)
    echo: bool = True
    baud: int = DEFAULT_BAUD
    mode: str = "P"
    pwr_sp: float = 20.0
    cur_sp: float = 500.0
    on: bool = False
    interlock_closed: bool = True
    base_temp_alarm: bool = False          # reports 46 °C and an alarm; shuts down after 2 min
    base_temp_c: float = 31.5
    neg5v_alarm: bool = False
    weak_diode: bool = False               # ~15 % efficiency: 20 mW is unreachable
    op_seconds: float = 2000 * 3600 + 20 * 60
    _t0: float = field(default_factory=time.monotonic)     # start of the warm-up wait
    _last: float = field(default_factory=time.monotonic)   # time of the last model step
    _current: float = 0.0                  # the model's diode current, mA
    _base_alarm_since: float | None = None
    _emit_since: float | None = None       # when the diode started being driven
    _lock: threading.Lock = field(default_factory=threading.Lock)

    # ---- the model ---------------------------------------------------------------------

    def warming_up(self) -> bool:
        return time.monotonic() - self._t0 < self.warmup_s

    def _efficiency(self) -> float:
        """Conversion efficiency is low until the waveguide reaches its phase-matching
        temperature; modelled as an exponential rise from 25 % to 100 %."""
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
        """The current the servo is heading for."""
        if not self.on or not self.interlock_closed or self.warming_up():
            return 0.0
        if self.mode == "I":
            return min(self.cur_sp, 0.95 * self.cur_lim)
        needed = self.threshold_ma + math.sqrt(max(self.pwr_sp, 0.0) / self._k())
        return min(needed, self.cur_lim)

    def _step(self) -> None:
        """Advance the model to now (called before every command)."""
        now = time.monotonic()
        dt = now - self._last
        self._last = now
        if self.base_temp_alarm:
            if self._base_alarm_since is None:
                self._base_alarm_since = now
            elif now - self._base_alarm_since > 120:
                self.on = False    # manual: a base-plate alarm > 2 min shuts the laser down
        else:
            self._base_alarm_since = None
        driven = self.on and self.interlock_closed and not self.warming_up()
        if driven and self._emit_since is None:
            self._emit_since = now
        elif not driven:
            self._emit_since = None
        tau = 0.6    # s, servo settling
        self._current += (self._target_current() - self._current) * (1 - math.exp(-dt / tau))
        if self.on and self._current > 1:
            self.op_seconds += dt    # like the real GOH: counts only while the laser is on

    def _power(self) -> float:
        above_threshold = max(self._current - self.threshold_ma, 0.0)
        p = self._k() * above_threshold ** 2
        if p > 0:
            p *= 1 + random.gauss(0, 0.003)
        return min(p, self.pwr_lim * 1.1)

    def _measured_current(self) -> float:
        if self._current <= 1:
            return 0.0
        # In power mode the real current wanders a few mA while the output is stable.
        wander = 4 * math.sin(time.monotonic() * 2 * math.pi / 7) if self.mode == "P" else 0
        return max(self._current + wander + random.gauss(0, 1.5), 0.0)

    def _alarms(self) -> list[str]:
        alarms = []
        if not self.interlock_closed:
            alarms.append("INTERLOCK")
        if self.base_temp_alarm:
            alarms.append("BASE_TEMP")    # the real alarm text is unknown
        if self.neg5v_alarm:
            alarms.append("-5V")          # the real alarm text is unknown
        if self._at_current_limit():
            alarms.append("CUR")
        return alarms

    def _at_current_limit(self) -> bool:
        return self.on and self.mode == "P" and self._current >= self.cur_lim - 0.5

    def _run_code(self, warmed_up: bool) -> int:
        if self._emit_since is None:
            return RUN_WARMING_UP if self.on and self.interlock_closed else RUN_STOPPED
        if self.mode == "I":
            return RUN_CURRENT_MODE
        return RUN_POWER_MODE if warmed_up else RUN_WARMING_UP

    # ---- the status replies, laid out like the real laser's (bench 2026-12-14) ---------

    def _gs(self) -> str:
        """GET_STATUS with the real laser's 22 fields. The run code (field 15) becomes 5
        once the simulated output has had 1.5 time constants to settle."""
        since = None if self._emit_since is None else time.monotonic() - self._emit_since
        warmed_up = since is not None and since >= 1.5 * self.startup_tau_s
        timer = 360 if warmed_up else (0 if since is None else int(since / 2))
        phase = 8 if not self.on else (10 if warmed_up else 11)
        load = self._current / 550.0
        fields = [20.0, 20.0, 31.06, self._wgp_temp(),
                  46.0 if self.base_temp_alarm else self.base_temp_c,
                  self.pwr_sp, self._power(), self.cur_sp, self._measured_current(),
                  -150 - 200 * load if self._current > 1 else 0.0, 305.0 if self.on else 0.0,
                  0, 0, 0, self._run_code(warmed_up), timer, 1, 0, 0,
                  self.cur_lim, self.pwr_lim, phase]
        return ";".join(f"{v:.2f}" if isinstance(v, float) else str(v) for v in fields)

    def _qsp(self) -> str:
        """QSP with the real laser's layout, including the waveguide target's per-power
        offset (-0.021 °C per mW)."""
        target_c = 31.06 - (0.021 * self._power() if self._current > 1 else 0.0)
        wgp_counts = round((target_c - WGP_COUNTS_OFFSET_C) / WGP_COUNTS_SLOPE_C)
        status = (0x61 | (0x08 if self.on else 0) | (0x04 if self._current <= 1 else 0)
                  | (0x02 if self.on and self.mode == "P" else 0))
        if not self.interlock_closed:
            status = 0x85 if self.on else 0xE5    # bench: paused (resumes when closed) / off
        return (f"(qsp) 1100;{wgp_counts};3481;25;{status};{self.cur_sp * 4.096:.0f};"
                f"{self.pwr_sp * 163.8:.0f}#\r\n(wsaon)#\r\n(winfoff)#")

    def _query(self) -> str:
        """QUERY with the bits laid out per the manual's Table 10, ok = 0 / bad = 1."""
        emitting = self._current > 1
        power = self._power()
        in_spec = emitting and self.mode == "P" and abs(power - self.pwr_sp) < 0.03 * self.pwr_sp
        digital_in = (1 | (emitting << 1) | ((self.mode == "P") << 2)
                      | (self.interlock_closed << 5) | (1 << 6))
        digital_out_1 = ((self.neg5v_alarm << 0) | ((self.mode == "P") << 1)
                         | ((not emitting) << 3) | ((not in_spec) << 4)
                         | ((not self.base_temp_alarm) << 5) | ((not self.neg5v_alarm) << 6)
                         | ((not self.interlock_closed) << 7))
        digital_out_2 = ((self._at_current_limit() << 4)
                         | ((emitting and self.mode == "P" and not in_spec) << 5))
        current_counts = self._current / 1000 / 0.0005
        power_counts = power * 4096 / 60
        return (f"(query) 2000;3106;{power_counts:.0f};{current_counts:.0f};-34;39;"
                f"{digital_in};{digital_out_1};{digital_out_2};2;360;2;0#")

    # ---- commands ------------------------------------------------------------------------

    def handle(self, line: str) -> str:
        """Answer one command line, in the manual's format (echo, reply, '>' prompt)."""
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
        command = _ALIASES.get(parts[0].upper(), parts[0].upper())
        args = parts[1:]
        if command in _REFUSED_IN_WARMUP and self.warming_up():
            return _WARMUP_REFUSAL

        def arg(i: int = 0) -> float:
            return float(args[i])

        try:
            if command == "GC":
                return f"{self._measured_current():.1f} mA"
            if command == "GP":
                return f"{self._power():.2f} mW"
            if command == "GCS":
                return f"{self.cur_sp:g} mA"
            if command == "GPS":
                return f"{self.pwr_sp:g} mW"
            if command == "GCL":
                return f"{self.cur_lim:.1f} mA"
            if command == "GPL":
                return f"{self.pwr_lim:g} mW"
            if command == "GBT":
                base = 46.0 if self.base_temp_alarm else self.base_temp_c
                return f"{base + random.gauss(0, 0.05):.1f} C"
            if command == "GLT":
                return f"{20 + random.gauss(0, 0.01):.2f} C"
            if command == "GLTS":
                return "20 C"
            if command == "GWT":
                return f"{self._wgp_temp() + random.gauss(0, 0.005):.2f} C"
            if command == "GWTS":
                return "31.06 C"
            if command == "GLTC":
                load = self._current / 550.0
                return f"{-150 - 200 * load + random.gauss(0, 2):.1f} mA"
            if command == "GWTC":
                return f"{305 + random.gauss(0, 2):.1f} mA"
            if command == "GA":
                return "; ".join(self._alarms()) or "OK"    # bench: " OK" with no alarms
            if command == "GV":
                return "Ver 0.80 (simulator)"
            if command == "GOH":
                s = int(self.op_seconds)
                return f"{s // 3600} Hours {s % 3600 // 60} Minutes {s % 60} Sec"
            if command == "GB":
                return str(self.baud)
            if command == "SB":
                if int(arg()) not in BAUD_RATES:
                    return "VALUE_RANGE"
                self.baud = int(arg())
                return "OK"
            if command == "GE":
                return "ON" if self.echo else "OFF"
            if command == "SE":
                if not args or args[0].upper() not in ("ON", "OFF"):
                    return "SYNTAX"
                self.echo = args[0].upper() == "ON"
                return "OK"
            if command == "GM":
                if self.mode == "P":
                    return f"MODE: P {self.pwr_sp:g}mW"
                return f"MODE: I {self.cur_sp:g}mA"
            if command == "SM":
                mode, value = args[0].upper(), arg(1)
                if mode == "P":
                    if not 0 <= value <= self.pwr_lim:
                        return "VALUE_RANGE"
                    self.mode, self.pwr_sp = "P", value
                elif mode == "I":
                    if not 0 <= value <= 0.95 * self.cur_lim:
                        return "VALUE_RANGE"
                    self.mode, self.cur_sp = "I", value
                else:
                    return "SYNTAX"
                return "OK"
            if command == "SP":
                if not 0 <= arg() <= self.pwr_lim:
                    return "VALUE_RANGE"
                self.pwr_sp = arg()
                return "OK"
            if command == "SC":
                if not 0 <= arg() <= 0.95 * self.cur_lim:
                    return "VALUE_RANGE"
                self.cur_sp = arg()
                return "OK"
            if command == "LON":
                if not self.interlock_closed:
                    return "INTERNAL_ERROR"
                self.on = True
                return "OK"
            if command == "LOFF":
                self.on = False
                return "OK"
            if command == "H":
                return "\r\n".join(f"{long}({short})" for long, short in sorted(_ALIASES.items())
                                   if long != "?")
            if command == "QUERY":
                return self._query()
            if command == "GS":
                return self._gs()
            if command == "QSP":
                return self._qsp()
        except (IndexError, ValueError):
            return "SYNTAX"
        return "SYNTAX"
