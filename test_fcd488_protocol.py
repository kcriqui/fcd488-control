"""Tests for fcd488_protocol, fcd488_monitoring, fcd488_history and fcd488_simulator (no GUI,
no hardware).

Run with:  python -m pytest  (or python test_fcd488_protocol.py)"""

import math
import time
import unittest
from array import array

from fcd488_history import History, thin
from fcd488_monitoring import (ALARM, OFF, RAMPING, SETTLING, STABLE, HealthMonitor,
                               StabilityCriteria, StabilityTracker, describe_alarm)
from fcd488_protocol import (BLOCKED_COMMANDS, FCD488, LaserError, LinkError, clean_reply,
                             decode_query,
                             laser_enabled, parse_alarms, parse_gs, parse_mode, parse_number,
                             parse_qsp, warmup_done)
from fcd488_simulator import _ALIASES, SimTransport, SimulatedFCD488


class ParsingTests(unittest.TestCase):
    """Reply formats copied from the manual's examples."""

    def test_clean_reply_strips_prompt_and_echo(self):
        self.assertEqual(clean_reply("GET_CUR\r\n>501.2 mA\r\n>", "GET_CUR"), "501.2 mA")
        self.assertEqual(clean_reply(">19.98 mW\r\n>"), "19.98 mW")

    def test_numbers(self):
        self.assertEqual(parse_number("501.2 mA"), 501.2)
        self.assertEqual(parse_number("-305.0 mA"), -305.0)
        self.assertEqual(parse_number("32 C"), 32.0)

    def test_errors_raise(self):
        for token in ("VALUE_RANGE", "SYNTAX", "NO_PWD", "INTERNAL_ERROR"):
            with self.assertRaises(LaserError):
                parse_number(token)

    def test_mode_formats(self):
        self.assertEqual(parse_mode("MODE: I 500mA"), ("I", 500.0))
        self.assertEqual(parse_mode("MODE: P 20mW"), ("P", 20.0))
        self.assertEqual(parse_mode("MODE_PWR")[0], "P")
        self.assertEqual(parse_mode("MODE_CUR")[0], "I")

    def test_alarms(self):
        self.assertEqual(parse_alarms("CUR; INTERLOCK"), ["CUR", "INTERLOCK"])
        self.assertEqual(parse_alarms(""), [])
        self.assertEqual(parse_alarms("NONE"), [])
        self.assertEqual(parse_alarms(" OK"), [])     # what the bench lasers answer

    def test_alarm_text_containing_error_is_an_alarm(self):
        self.assertEqual(parse_alarms("CUR; SUPPLY_ERROR"), ["CUR", "SUPPLY_ERROR"])
        for reply in ("ERROR: SYNTAX", "SYNTAX", "INTERNAL_ERROR"):
            with self.assertRaises(LaserError):
                parse_alarms(reply)


class BlockedCommandTests(unittest.TestCase):
    def test_never_send_list_is_blocked(self):
        # CLAUDE.md: never send these to a real laser; PWD is the service login.
        for name in ("PWD", "SB", "SCM", "SLC", "CSP", "SLP", "PSP"):
            self.assertIn(name, BLOCKED_COMMANDS)

    def test_long_names_are_blocked_too(self):
        for long_name, short_name in _ALIASES.items():
            if short_name in BLOCKED_COMMANDS:
                self.assertIn(long_name, BLOCKED_COMMANDS)

    def test_everyday_commands_are_not_blocked(self):
        for name in ("SP", "SC", "SM", "SE", "LON", "LOFF", "GA", "GS", "QSP", "QUERY", "HELP"):
            self.assertNotIn(name, BLOCKED_COMMANDS)


class StatusReadTests(unittest.TestCase):
    """read_status must survive single bad replies, and give up quickly on a dead link."""

    class Transport(SimTransport):
        """A simulator link where chosen commands answer differently, or not at all."""

        def __init__(self, replies: dict):
            super().__init__(SimulatedFCD488(warmup_s=0.0, echo=False))
            self.replies = replies
            self.sent: list[str] = []

        def transact(self, command: str) -> str:
            self.sent.append(command)
            if command not in self.replies:
                return super().transact(command)
            if self.replies[command] is None:
                raise LinkError(f"no reply to {command!r}")
            return self.replies[command]

    def test_rejected_alarm_read_keeps_the_rest(self):
        status = FCD488(self.Transport({"GA": "ERROR: SYNTAX"})).read_status()
        self.assertIsNone(status["alarms"])
        self.assertIsNotNone(status["base_temp"])
        self.assertEqual(status["mode"], "P")
        self.assertIsNotNone(status["qsp"])

    def test_one_silent_command_is_tolerated(self):
        status = FCD488(self.Transport({"GLT": None, "GA": None})).read_status()
        self.assertIsNone(status["ld_temp"])
        self.assertIsNone(status["alarms"])
        self.assertIsNotNone(status["wgp_temp"])

    def test_dead_link_gives_up_after_two_commands(self):
        transport = self.Transport({command: None for command in ("GBT", "GLT", "GWT")})
        with self.assertRaises(LinkError):
            FCD488(transport).read_status()
        self.assertEqual(transport.sent, ["GBT", "GLT"])


class SimulatorTests(unittest.TestCase):
    def setUp(self):
        self.sim = SimulatedFCD488(warmup_s=0.0)
        self.laser = FCD488(SimTransport(self.sim))

    def test_init_session(self):
        info = self.laser.init_session()
        self.assertEqual(info.mode, "P")
        self.assertEqual(info.pwr_limit, 22)   # GPL says 25; the real limit is 22 mW
        self.assertEqual(info.cur_limit, 850)
        self.assertFalse(self.sim.echo)

    def test_power_mode_tracks_setpoint(self):
        self.laser.set_mode("P", 15)
        self.laser.laser_on()
        self.sim._current = 0
        time.sleep(0.05)
        for _ in range(3):  # let the 0.6 s servo settle
            time.sleep(1.2)
            self.laser.read_power()
        self.assertAlmostEqual(self.laser.read_power(), 15, delta=0.5)

    def test_current_mode_and_limits(self):
        self.laser.set_mode("I", 450)
        self.assertEqual(self.sim.mode, "I")
        with self.assertRaises(LaserError):
            self.laser.set_mode("I", 900)   # > 0.95 * 850
        with self.assertRaises(LaserError):
            self.laser.set_mode("P", 30)    # > 25 mW limit

    def test_interlock(self):
        self.sim.interlock_closed = False
        self.assertIn("INTERLOCK", self.laser.read_status()["alarms"])
        with self.assertRaises(LaserError):
            self.laser.laser_on()

    def test_warmup_refuses_setpoints_but_not_laser_off(self):
        laser = FCD488(SimTransport(SimulatedFCD488(warmup_s=60)))
        with self.assertRaisesRegex(LaserError, "ignored during warmup"):   # the real reply
            laser.set_mode("P", 21)
        laser.laser_off()                                 # bench: obeyed during warm-up
        self.assertGreaterEqual(laser.read_current(), 0)  # passive reads still work

    def test_long_and_short_names(self):
        self.assertEqual(self.laser.raw("GET_PWR_LIM"), self.laser.raw("GPL"))


class AlarmTests(unittest.TestCase):
    def test_documented_alarms(self):
        self.assertEqual(describe_alarm("INTERLOCK").title, "Interlock open")
        self.assertTrue(describe_alarm("INTERLOCK").verified)
        self.assertEqual(describe_alarm("CUR").title, "Diode current at limit")

    def test_guessed_alarm_names(self):
        for code in ("BASE_TEMP", "BASE PLATE", "BP"):
            info = describe_alarm(code)
            self.assertEqual(info.severity, "critical", code)
            self.assertFalse(info.verified)
        for code in ("-5V", "NEG_5V", "VEE"):
            self.assertEqual(describe_alarm(code).title, "-5 V supply fault", code)

    def test_unknown_alarm(self):
        self.assertIn("Undocumented", describe_alarm("WGP_TEMP_HI").title)


class ParseModeTests(unittest.TestCase):
    def test_bench_replies(self):
        # Real FCD488 2026-12-14: off at power-up, then running.
        self.assertEqual(parse_mode("MODE: I 469.20 mA"), ("I", 469.2))
        self.assertEqual(parse_mode("MODE: P 22.00 mW"), ("P", 22.0))


class LaserEnabledTests(unittest.TestCase):
    """On/off as the laser reports it (QSP status bit 0x08, else the GS run code)."""

    @staticmethod
    def qsp(status: int) -> dict:
        return parse_qsp(f"(qsp) 1100;3039;3481;25;{status};1391;3603#")

    @staticmethod
    def gs(run_code: int) -> dict:
        return parse_gs(";".join(["0"] * 14 + [str(run_code)] + ["0"] * 7))

    def test_bench_status_values(self):
        self.assertFalse(laser_enabled(self.qsp(101), None))      # off
        for status in (107, 105, 125, 123, 127, 111):     # running; values seen in warm-up
            self.assertTrue(laser_enabled(self.qsp(status), None), status)

    def test_interlock_pauses_the_laser_and_it_resumes(self):
        self.assertTrue(laser_enabled(self.qsp(133), None))       # bench: paused, will resume
        self.assertFalse(laser_enabled(self.qsp(229), None))      # bench: open, after LASER OFF
        sim = SimulatedFCD488(warmup_s=0.0)
        laser = FCD488(SimTransport(sim))
        laser.laser_on()
        sim.interlock_closed = False
        status = laser.read_status()
        self.assertEqual((status["laser_enabled"], status["alarms"]), (True, ["INTERLOCK"]))
        sim.interlock_closed = True                               # no LON sent
        time.sleep(0.2)
        self.assertIs(laser.read_status()["laser_enabled"], True)
        sim.interlock_closed = False
        laser.laser_off()
        self.assertIs(laser.read_status()["laser_enabled"], False)
        sim.interlock_closed = True
        self.assertIs(laser.read_status()["laser_enabled"], False)

    def test_run_code_when_qsp_is_missing(self):
        self.assertIs(laser_enabled(None, self.gs(1)), False)     # stopped after LASER OFF
        self.assertIs(laser_enabled(None, self.gs(5)), True)
        self.assertIs(laser_enabled(None, self.gs(2)), True)
        self.assertIsNone(laser_enabled(None, self.gs(0)))        # also seen before LASER ON
        self.assertIsNone(laser_enabled(None, None))

    def test_simulator_reports_on_and_off(self):
        laser = FCD488(SimTransport(SimulatedFCD488(warmup_s=0.0)))
        self.assertIs(laser.read_status()["laser_enabled"], False)
        laser.laser_on()
        self.assertIs(laser.read_status()["laser_enabled"], True)
        laser.laser_off()
        self.assertIs(laser.read_status()["laser_enabled"], False)


class QspTests(unittest.TestCase):
    def test_bench_replies(self):
        # Laser 2, 2026-12-14: steady at 22 mW, then a power step (target slewing).
        r = parse_qsp("(qsp) 1100;3039;3481;25;107;1391;3603#\r\n(wsaon)#\r\n(winfoff)#")
        self.assertEqual((r["status"], r["cur_sp_raw"], r["pwr_sp_raw"]), (107, 1391, 3603))
        self.assertAlmostEqual(r["wgp_target_c"], 39.33, places=2)   # GWT read 39.33 then
        self.assertTrue(r["wsa"])
        r = parse_qsp("(qsp) 1100;3065;3481;25;107;1391;1638#\r\n(wsaoff)#\r\n(winfoff)#")
        self.assertFalse(r["wsa"])
        # At power-up the target is the stored GWTS value, 37.71 °C.
        r = parse_qsp("(qsp) 1100;2876;3481;25;101;1391;3603#\r\n(wsaon)#\r\n(winfoff)#")
        self.assertAlmostEqual(r["wgp_target_c"], 37.71, delta=0.02)

    def test_not_qsp(self):
        self.assertIsNone(parse_qsp("SYNTAX"))
        self.assertIsNone(parse_qsp("(qsp) 1;2;3#"))

    def test_status_reads_live_waveguide_target(self):
        laser = FCD488(SimTransport(SimulatedFCD488(warmup_s=0)))
        s = laser.read_status()
        self.assertIsNotNone(s["qsp"])
        self.assertAlmostEqual(s["wgp_target"], 31.06, delta=0.02)


class GetStatusTests(unittest.TestCase):
    # Real FCD488 replies, cold start 2026-12-14
    WARMING = ("20.00;18.45;44.24;27.75;20.34;22.00;0.00;469.20;0.00;76.19;990.51;1074;0;1;0;"
               "1;1;0;0.00;850.00;25;11")
    READY = ("20.00;20.03;45.86;45.85;20.87;22.00;22.00;469.20;477.17;-164.11;539.21;2633;30;1;"
             "5;360;1;0;142.95;850.00;25;10")

    def test_parse_bench_replies(self):
        g = parse_gs(self.READY)
        self.assertEqual(g["wgp_temp_sp"], 45.86)
        self.assertEqual(g["power"], 22.0)
        self.assertTrue(warmup_done(g))
        self.assertFalse(warmup_done(parse_gs(self.WARMING)))

    def test_current_mode_counts_as_warmed_up(self):
        # Same laser after SM I 450 (code 2)
        g = parse_gs("20.00;20.00;45.86;45.87;20.87;22.00;21.37;450.00;456.90;-170.0;539.21;"
                     "2633;30;1;2;360;1;0;142.95;850.00;25;10")
        self.assertTrue(warmup_done(g))

    def test_not_a_gs_reply(self):
        self.assertIsNone(parse_gs("ERROR: SYNTAX"))
        self.assertIsNone(warmup_done(parse_gs("1;2;3")))

    def test_simulator_becomes_ready(self):
        sim = SimulatedFCD488(warmup_s=0.0, startup_tau_s=0.5)   # ready 0.75 s after output
        laser = FCD488(SimTransport(sim))
        laser.laser_on()
        time.sleep(0.05)
        laser.read_current()
        self.assertFalse(laser.read_status()["warmup_done"])               # a status read takes ~0.15 s
        time.sleep(0.8)
        self.assertTrue(laser.read_status()["warmup_done"])


class HealthMonitorTests(unittest.TestCase):
    def test_power_warning_needs_persistence(self):
        m = HealthMonitor()
        m.update_sample(0.0, 15.0, "P", 20.0, emitting=True)
        self.assertEqual(m.active, [])
        m.update_sample(4.0, 15.0, "P", 20.0, emitting=True)
        self.assertEqual(m.active, [])
        m.update_sample(5.5, 15.0, "P", 20.0, emitting=True)
        self.assertEqual([w.key for w in m.active], ["power"])
        m.update_sample(6.0, 19.9, "P", 20.0, emitting=True)   # back in spec
        self.assertEqual(m.active, [])

    def test_no_power_warning_when_off_or_current_mode(self):
        m = HealthMonitor()
        for t in range(10):
            m.update_sample(t, 0.0, "P", 20.0, emitting=False)
            m.update_sample(t, 5.0, "I", 20.0, emitting=True)
        self.assertEqual(m.active, [])

    def test_temperature_warnings(self):
        m = HealthMonitor()
        w = HealthMonitor.TEMP_WARMUP_S
        hot = {"base_temp": 41.0, "ld_temp": 20.0, "wgp_temp": 32.0}
        m.update_status(0.0, hot, 20.0, 31.06)                   # laser on from t=0
        self.assertEqual([w.key for w in m.active], ["base"])   # immediate
        m.update_status(w, hot, 20.0, 31.06)                     # warm-up over, drift starts
        self.assertEqual([w.key for w in m.active], ["base"])
        m.update_status(w + 11.0, hot, 20.0, 31.06)
        self.assertEqual([w.key for w in m.active], ["base", "wgp_temp"])
        m.update_status(w + 12.0, {"base_temp": 30.0, "ld_temp": 20.0, "wgp_temp": 31.1},
                        20.0, 31.06)
        self.assertEqual(m.active, [])

    def test_no_temperature_warnings_while_laser_off(self):
        # Bench 2026-12-14: laser off, TECs idle at ambient, far from setpoint.
        m = HealthMonitor()
        idle = {"base_temp": 19.3, "ld_temp": 19.55, "wgp_temp": 19.6}
        for t in range(0, 300, 3):
            m.update_status(float(t), idle, 20.0, 44.24, laser_on=False)
        self.assertEqual(m.active, [])

    def test_no_temperature_warnings_during_warmup(self):
        m = HealthMonitor()
        cold = {"base_temp": 18.2, "ld_temp": 23.1, "wgp_temp": 31.3}
        for t in range(0, int(HealthMonitor.TEMP_WARMUP_S), 3):
            m.update_status(float(t), cold, 20.0, 44.24, laser_on=True)
        self.assertEqual(m.active, [])

    def test_temperature_warning_clears_when_laser_turns_off(self):
        m = HealthMonitor()
        drift = {"base_temp": 18.2, "ld_temp": 20.0, "wgp_temp": 46.0}
        for t in range(0, 100, 3):
            m.update_status(float(t), drift, 20.0, 44.24, laser_on=True)
        self.assertEqual([w.key for w in m.active], ["wgp_temp"])
        m.update_status(101.0, drift, 20.0, 44.24, laser_on=False)
        self.assertEqual(m.active, [])


class StabilityTests(unittest.TestCase):
    def run_seq(self, tracker, start, stop, power, current=550.0, step=0.5, sp=20.0, mode="P"):
        t = start
        while t <= stop:
            p = power(t) if callable(power) else power
            i = current(t) if callable(current) else current
            tracker.update_sample(t, i, p, mode, sp)
            t += step
        return tracker.state

    def test_startup_sequence(self):
        tr = StabilityTracker()
        tr.update_alarms([])
        self.assertEqual(self.run_seq(tr, 0, 2, 0.0), OFF)
        self.assertEqual(self.run_seq(tr, 2.5, 4, 8.0), RAMPING)
        self.assertEqual(self.run_seq(tr, 4.5, 20, 20.0), SETTLING)   # window not full
        self.assertIn("collecting", tr.reasons[-1])
        self.assertEqual(self.run_seq(tr, 20.5, 40, 20.0), STABLE)
        self.assertAlmostEqual(tr.time_to_stable, 32.0, delta=1.0)    # from first output at 2.5 s

    def test_current_fluctuation_ignored_by_default(self):
        tr = StabilityTracker()
        tr.update_alarms([])
        wobble = lambda t: 550 + 15 * math.sin(t)                     # ±15 mA
        self.assertEqual(self.run_seq(tr, 0, 40, 20.0, current=wobble), STABLE)

    def test_current_trend_check_when_enabled(self):
        tr = StabilityTracker(StabilityCriteria(current_slope_ma_min=2.0))
        tr.update_alarms([])
        falling = lambda t: 800 - 0.5 * t                              # -30 mA/min
        self.assertEqual(self.run_seq(tr, 0, 40, 20.0, current=falling), SETTLING)
        self.assertTrue(any("current drifting" in r for r in tr.reasons))

    def test_temperatures_do_not_block_stable(self):
        # Stable depends on the output only.
        tr = StabilityTracker()
        tr.update_alarms([])   # temperatures are not passed in at all
        self.assertEqual(self.run_seq(tr, 0, 40, 20.0), STABLE)

    def test_noise_blocks_stable(self):
        tr = StabilityTracker()
        tr.update_alarms([])
        noisy = lambda t: 20.0 + (0.3 if int(t * 2) % 2 else -0.3)     # 1.5% RMS
        self.assertEqual(self.run_seq(tr, 0, 40, noisy), SETTLING)
        self.assertTrue(any("noise" in r for r in tr.reasons))

    def test_hysteresis_and_alarm(self):
        tr = StabilityTracker()
        tr.update_alarms([])
        self.run_seq(tr, 0, 40, 20.0)
        self.assertEqual(self.run_seq(tr, 40.5, 42, 20.3), STABLE)    # 1.5% stays inside 2x band
        tr.update_alarms(["CUR"])
        self.assertEqual(self.run_seq(tr, 42.5, 43, 20.0), ALARM)
        tr.update_alarms([])
        self.assertEqual(self.run_seq(tr, 43.5, 60, 20.0), SETTLING)  # fresh 30 s hold needed
        self.assertEqual(self.run_seq(tr, 60.5, 75, 20.0), STABLE)
        self.assertAlmostEqual(tr.time_to_stable, 30.0, delta=1.0)    # first-time value kept

    def test_simulated_startup_reaches_stable(self):
        sim = SimulatedFCD488(warmup_s=0.0, startup_tau_s=1.0)
        laser = FCD488(SimTransport(sim))
        laser.laser_on()
        tr = StabilityTracker(StabilityCriteria(window_s=3.0))
        start = time.monotonic()
        while time.monotonic() - start < 12 and tr.state != STABLE:
            tr.update_alarms(laser.read_status()["alarms"])
            tr.update_sample(time.monotonic(), laser.read_current(), laser.read_power(), "P", 20.0)
            time.sleep(0.1)
        self.assertEqual(tr.state, STABLE, tr.reasons)


class HistoryTests(unittest.TestCase):
    """The chart's memory: bounded, the newest readings exact, older ones as lows and highs."""

    def fill(self, history, count, value=lambda i: 22.0):
        for i in range(count):
            history.append(float(i), value(i))      # one reading a second, from t = 0

    def test_short_run_is_kept_as_read(self):
        h = History(max_points=64)
        self.fill(h, 64, value=lambda i: i * 0.5)
        self.assertEqual(list(h.times), [float(i) for i in range(64)])
        self.assertEqual(list(h.values), [i * 0.5 for i in range(64)])

    def test_never_more_than_max_points(self):
        h = History(max_points=64)
        for i in range(5000):
            h.append(float(i), 22.0)
            self.assertLessEqual(len(h), 64)

    def test_newest_half_is_exact(self):
        h = History(max_points=64)
        self.fill(h, 5000, value=lambda i: i % 7)
        self.assertEqual(list(h.times[-32:]), [float(i) for i in range(4968, 5000)])
        self.assertEqual(list(h.values[-32:]), [i % 7 for i in range(4968, 5000)])

    def test_dropout_and_peak_survive_any_number_of_thinnings(self):
        def value(i):
            return 3.0 if i == 100 else 25.5 if i == 2000 else 22.0   # one reading each
        h = History(max_points=64)
        self.fill(h, 100_000, value)
        self.assertGreater(h.spacing, 1000)                  # thinned many times over
        self.assertEqual(min(h.values), 3.0)
        self.assertEqual(max(h.values), 25.5)
        # Their times are still right to within the overview's spacing.
        self.assertAlmostEqual(h.times[h.values.index(3.0)], 100, delta=h.spacing)
        self.assertAlmostEqual(h.times[h.values.index(25.5)], 2000, delta=h.spacing)

    def test_overview_covers_the_whole_run_evenly(self):
        h = History(max_points=64)
        self.fill(h, 100_000, value=lambda i: i % 5)
        times = list(h.times)
        self.assertEqual(times, sorted(times))
        self.assertLess(times[0], h.spacing)                 # still starts at the start
        self.assertGreaterEqual(h.overview_len, 64 // 8)
        # No hole in the old part: neighbouring points are never further apart than two
        # groups of readings. (Thinning the oldest points again and again, without the
        # even spacing, would leave the start of a long run with almost no points.)
        steps = [b - a for a, b in zip(times, times[1:])]
        self.assertLessEqual(max(steps), 2 * h.spacing)

    def test_thin_keeps_lowest_and_highest_in_order(self):
        times = array("d", range(8))
        values = array("d", [5, 9, 1, 5,   7, 7, 7, 7])     # a dip after a peak; a flat group
        kept_times, kept_values = thin(times, values, 4)
        self.assertEqual(list(kept_times), [1, 2, 4, 7])     # flat group: its two ends
        self.assertEqual(list(kept_values), [9, 1, 7, 7])

    def test_thin_passes_over_missing_readings(self):
        nan = math.nan
        times = array("d", range(12))
        values = array("d", [nan, 31.0, nan, 31.2,   nan, nan, 30.5, nan,   nan, nan, nan, nan])
        kept_times, kept_values = thin(times, values, 4)
        self.assertEqual(list(kept_times[:2]), [1, 3])       # lowest and highest reading
        self.assertEqual(list(kept_values[:2]), [31.0, 31.2])
        self.assertEqual(kept_times[3], 6)                   # a lone reading is kept,
        self.assertEqual(kept_values[3], 30.5)
        self.assertTrue(math.isnan(kept_values[2]))          # with the gap beside it
        self.assertTrue(all(math.isnan(v) for v in kept_values[4:]))   # no readings: a gap

    def test_clear(self):
        h = History(max_points=64)
        self.fill(h, 1000)
        h.clear()
        self.assertEqual((len(h), h.overview_len, h.spacing), (0, 0, 2))
        h.append(5.0, 1.0)
        self.assertEqual((list(h.times), list(h.values)), ([5.0], [1.0]))


class QueryTests(unittest.TestCase):
    MANUAL_EXAMPLE = "(query) 1400;3106;0;1610;-34;39;2;41;0;2;360;2;0#"

    def test_manual_example(self):
        text = "\n".join(decode_query(self.MANUAL_EXAMPLE))
        self.assertIn("WGP temperature: 31.06", text)
        self.assertIn("Pump diode current: 805.0 mA", text)
        self.assertIn("Internal fault: 1 = BAD", text)      # 41 = 0b00101001
        self.assertIn("LED internal fault: 0 = LIT", text)  # consistent with bit 0
        self.assertIn("Interlock fault: 0 = ok", text)
        self.assertIn("10-13 (listed N/A): 2; 360; 2; 0", text)

    def test_short_reply_rejected(self):
        with self.assertRaises(LinkError):
            decode_query("(query) 1;2;3#")

    def test_simulator_query_reflects_interlock(self):
        sim = SimulatedFCD488(warmup_s=0.0, interlock_closed=False)
        text = "\n".join(decode_query(FCD488(SimTransport(sim)).raw("QUERY")))
        self.assertIn("Interlock fault: 1 = BAD", text)


if __name__ == "__main__":
    unittest.main()
