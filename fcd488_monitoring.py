"""Judging the laser's health from its readings: alarm descriptions, warnings worked out by
this program, and the "is the output stable yet?" check.

Three different things, kept apart on purpose:
  * Alarms are reported by the laser itself (GET_ALARM). describe_alarm() turns the short
    codes into plain language.
  * Warnings (HealthMonitor) are computed here from the readings: power off its setpoint,
    a hot base plate, a temperature off its setpoint. The laser doesn't report these.
  * Stability (StabilityTracker) decides when the output has been steady long enough to be
    called Stable. It judges the output only; the GUI combines it with the laser's own
    warm-up flag (GS run code) to show OFF / WARMUP / CURRENT / SETTLING / STABLE / FAULT.

No Qt imports: tested in test_fcd488_protocol.py.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# ==========================================================================================
# Alarms reported by the laser
# ==========================================================================================

@dataclass(frozen=True)
class AlarmInfo:
    code: str          # as the laser reported it, e.g. "INTERLOCK"
    severity: str      # "critical" (the laser may shut itself down) or "fault"
    title: str
    detail: str
    verified: bool     # True if the manual shows this exact alarm text


# (pattern, severity, title, detail, verified). The manual only shows "CUR" and "INTERLOCK"
# as GET_ALARM text, and the bench lasers have only shown INTERLOCK so far. The base-plate
# and -5 V alarm names are guesses, so they are matched loosely. Add the real texts here
# once they have been seen.
_ALARM_CATALOG = (
    (r"INTERLOCK|ILK", "fault", "Interlock open",
     "HD15 pins 1 and 3 are not connected. The laser doesn't emit while the "
     "interlock is open, but if it was on, it starts emitting again by itself as soon as the "
     "interlock closes. Press LASER OFF and keep clear of the beam before closing it.", True),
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

# Manual: a base-plate temperature alarm lasting more than 2 minutes shuts the laser down.
BASE_ALARM_SHUTDOWN_S = 120


def describe_alarm(code: str) -> AlarmInfo:
    """Plain-language description of an alarm code; unknown codes are marked Undocumented."""
    for pattern, severity, title, detail, verified in _ALARM_CATALOG:
        if re.search(pattern, code, re.I):
            return AlarmInfo(code, severity, title, detail, verified)
    return AlarmInfo(code, "fault", f"Undocumented alarm '{code}'",
                     "Not described in the manual. Note what the laser was doing and "
                     "try HELP or GET_STATUS in the console.", False)


def is_base_plate_alarm(code: str) -> bool:
    return describe_alarm(code).title.startswith("Base-plate")


# ==========================================================================================
# Warnings computed by this program
# ==========================================================================================

@dataclass(frozen=True)
class HealthWarning:
    key: str        # "power", "base", "ld_temp", "wgp_temp" (or "alarms", from the GUI)
    title: str
    detail: str


class HealthMonitor:
    """Turns readings into warnings. Each condition must last for a hold time before it
    becomes a warning, and the warning clears as soon as the condition does. `now` is
    monotonic seconds everywhere (time.monotonic()), so setting the computer's clock
    can't stretch or cut a hold time."""

    BASE_WARN_C = 40.0        # the laser's own base-plate limit is 45 °C
    TEMP_TOL_C = 0.5          # diode / waveguide temperature vs setpoint
    TEMP_HOLD_S = 10.0
    # Temperatures aren't checked until this long after LASER ON. Bench: the TECs only start
    # at LASER ON; the diode needs ~7 s and the waveguide ~12 s to reach their setpoints.
    TEMP_WARMUP_S = 60.0
    POWER_TOL_FRAC = 0.03     # power vs setpoint: ±3 %, but at least ±0.3 mW
    POWER_TOL_MIN_MW = 0.3
    POWER_HOLD_S = 5.0

    def __init__(self):
        self._condition_since: dict[str, float] = {}
        self._active: dict[str, HealthWarning] = {}
        self._on_since: float | None = None

    @property
    def active(self) -> list[HealthWarning]:
        return [self._active[key] for key in sorted(self._active)]

    def reset(self) -> None:
        self._condition_since.clear()
        self._active.clear()
        self._on_since = None

    def _check(self, key: str, condition: bool, now: float, hold_s: float,
               title: str, detail: str) -> None:
        """Raise the warning once `condition` has held for hold_s; clear it when it stops."""
        if not condition:
            self._condition_since.pop(key, None)
            self._active.pop(key, None)
            return
        since = self._condition_since.setdefault(key, now)
        if now - since >= hold_s:
            self._active[key] = HealthWarning(key, title, detail)

    def update_sample(self, now: float, power: float, mode: str,
                      pwr_setpoint: float, emitting: bool) -> None:
        """Check the output power. `emitting` should be False during the laser's warm-up:
        it steps its own power setpoint then (8, 18, 3 mW) and drops to 0 between steps."""
        tol = max(self.POWER_TOL_FRAC * pwr_setpoint, self.POWER_TOL_MIN_MW)
        off_setpoint = (emitting and mode == "P" and pwr_setpoint > 0
                        and abs(power - pwr_setpoint) > tol)
        self._check("power", off_setpoint, now, self.POWER_HOLD_S, "Power not in spec",
                    f"Output {power:.2f} mW vs setpoint {pwr_setpoint:g} mW for more than "
                    f"{self.POWER_HOLD_S:g} s (tolerance ±{tol:.2f} mW).")

    def update_status(self, now: float, status: dict,
                      ld_sp: float | None, wgp_sp: float | None,
                      laser_on: bool = True) -> None:
        """Check the temperatures. ld_sp / wgp_sp: the setpoints to compare with (for the
        waveguide, the live target from QSP: the laser moves it all the time).

        Bench (2026-12-14): with the laser off the TECs are idle (0 mA) and the temperatures
        sit at room temperature, far from their setpoints. So the temperature warnings are
        skipped while it is off, and for TEMP_WARMUP_S after it turns on."""
        if not laser_on:
            self._on_since = None
        elif self._on_since is None:
            self._on_since = now
        regulating = laser_on and now - self._on_since >= self.TEMP_WARMUP_S

        base = status.get("base_temp")
        self._check("base", base is not None and base >= self.BASE_WARN_C, now, 0.0,
                    "Base plate running hot",
                    f"Base plate at {base} °C; the laser alarms and later shuts down near "
                    "45 °C. Check the heat sink and airflow.")
        for key, name, value, setpoint in (("ld_temp", "Diode", status.get("ld_temp"), ld_sp),
                                           ("wgp_temp", "Waveguide", status.get("wgp_temp"),
                                            wgp_sp)):
            drifting = (regulating and value is not None and setpoint is not None
                        and abs(value - setpoint) > self.TEMP_TOL_C)
            self._check(key, drifting, now, self.TEMP_HOLD_S, f"{name} temperature off setpoint",
                        f"{name} at {value} °C vs setpoint {setpoint} °C "
                        f"(> ±{self.TEMP_TOL_C:g} °C); the TEC may be saturating. "
                        "Check heat-sinking.")


# ==========================================================================================
# Is the output stable?
# ==========================================================================================

@dataclass
class StabilityCriteria:
    """Thresholds for calling the output Stable; editable in Settings > Stability criteria.
    Bench: with these values laser 1 (run earlier the same evening) showed "Stable after
    0:31" (counted from the first output)."""
    window_s: float = 30.0              # every check must hold over this long
    power_band_pct: float = 1.0         # every sample within ±this % of the setpoint (power mode)
    power_noise_pct: float = 0.5        # RMS / mean over the window
    current_slope_ma_min: float = 0.0   # max |trend| of the diode current; 0 = not checked
    min_output_mw: float = 0.5          # below this the laser counts as not emitting
    exit_factor: float = 2.0            # once stable, the limits loosen by this factor


# The tracker's states. (The GUI shows its own, broader states; see the module docstring.)
OFF, RAMPING, SETTLING, STABLE, ALARM = "Off", "Ramping", "Settling", "Stable", "Alarm"


class StabilityTracker:
    """Classifies the output as Off / Ramping / Settling / Stable / Alarm from the readings.

    Why the diode current isn't checked by default: in power mode it wanders while the
    laser holds the output constant. Bench (laser 2, 22 mW): 313-326 mA over 10 minutes.
    Part of that is the waveguide dither (a +2.4 mA bump every 10-14 s, see QSP in
    fcd488_protocol.py); a slower drift of the 30-second average (316-324 mA over minutes)
    is not explained yet.
    Why temperatures aren't checked: the laser retunes the waveguide itself while running;
    stable output is what matters.

    The times passed in must come from a clock that never jumps (time.monotonic()), not
    the date and time: the hold period and the sample window are differences of them."""

    def __init__(self, criteria: StabilityCriteria | None = None):
        self.criteria = criteria or StabilityCriteria()
        self.reset()

    def reset(self) -> None:
        self.samples: list[tuple[float, float, float]] = []   # (time, current, power)
        self.state = OFF
        self.reasons: list[str] = []          # why it isn't Stable (shown as a tooltip)
        self.output_since: float | None = None   # first sample with output after Off
        self.hold_start: float | None = None     # start of the current hold period
        self.stable_since: float | None = None
        self.time_to_stable: float | None = None   # from first output to first Stable
        self._alarms: list[str] = []

    def update_alarms(self, alarms: list[str]) -> None:
        """Called with each status read. Any alarm means Alarm, and a fresh hold period
        once it clears."""
        self._alarms = list(alarms)

    def update_sample(self, now: float, current: float, power: float,
                      mode: str, pwr_setpoint: float) -> str:
        """Add one reading and return the new state. now: monotonic seconds (see the
        class docstring)."""
        c = self.criteria
        if power < c.min_output_mw:
            # No output: off, still warming up, between start-up passes, or interlocked.
            self.samples.clear()
            self.output_since = self.stable_since = self.time_to_stable = None
            self._set_state(ALARM if self._alarms else OFF,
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
            self._set_state(ALARM, [f"alarm: {', '.join(self._alarms)}"])
            return self.state

        loosen = c.exit_factor if self.state == STABLE else 1.0
        reasons = []
        powers = [p for _, _, p in self.samples]
        mean = sum(powers) / len(powers)
        if mode == "P" and pwr_setpoint > 0:
            band = c.power_band_pct * loosen / 100 * pwr_setpoint
            if abs(power - pwr_setpoint) > 10 * band and power < pwr_setpoint:
                self._set_state(RAMPING, [f"power {power:.2f} of {pwr_setpoint:g} mW"])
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
            self._set_state(SETTLING, reasons)
        else:
            if self.state != STABLE:
                self.stable_since = now
                if self.time_to_stable is None:
                    self.time_to_stable = now - self.output_since
            self._set_state(STABLE, [])
        return self.state

    def _current_slope_per_min(self) -> float:
        """Least-squares slope of the diode current over the window, in mA per minute."""
        times = [t for t, _, _ in self.samples]
        currents = [i for _, i, _ in self.samples]
        n = len(times)
        mean_t, mean_i = sum(times) / n, sum(currents) / n
        var_t = sum((t - mean_t) ** 2 for t in times)
        if var_t == 0:
            return 0.0
        return 60 * sum((t - mean_t) * (i - mean_i) for t, i in zip(times, currents)) / var_t

    def _set_state(self, state: str, reasons: list[str]) -> None:
        if state != STABLE:
            self.stable_since = None
        self.state = state
        self.reasons = reasons
