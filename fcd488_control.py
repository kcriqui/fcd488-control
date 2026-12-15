"""FCD488 Control - GUI for JDSU FCD488 / FCD488FC blue lasers over RS-232.

Run:  python fcd488_control.py            (or "FCD488 Control.exe")
      ... --selftest   runs the built-in simulator for ~12 s, writes logs, exits
      ... --simulator  adds "Simulator (no hardware)" to the port list, plus a
                       Simulator menu (for development; hidden otherwise)
Every connection writes a console log and a raw serial trace to the logs folder.
"""

from __future__ import annotations

import csv
import math
import platform
import queue
import re
import signal
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QSettings, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices, QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox, QComboBox,
                               QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout, QFrame,
                               QGroupBox, QHBoxLayout, QLabel, QLineEdit,
                               QMainWindow, QMessageBox, QPlainTextEdit,
                               QPushButton, QRadioButton, QScrollArea, QSplitter,
                               QVBoxLayout, QWidget)

from fcd488_protocol import (BAUD_RATES, BLOCKED_COMMANDS, DEFAULT_BAUD, FCD488,
                             HealthMonitor, LaserError, LaserInfo, LinkError,
                             SerialTransport, SimTransport, SimulatedFCD488,
                             StabilityCriteria, StabilityTracker, decode_query,
                             describe_alarm)
from fcd488_protocol import ALARM, OFF, RAMPING, SETTLING, STABLE
import fcd488_protocol
from shutdown_guard import ShutdownGuard
from fcd488_protocol import probe_port

APP_NAME = "FCD488 Control"
APP_VERSION = "1.0-beta (2026-10-03)"
COMPANY = "Starlight Photonics"
SUPPORT_EMAIL = "support@starlightphotonics.com"
SIM_PORT = "Simulator"
SLOW_POLL_S = 3.0
MAX_POLL_FAILURES = 5
CURRENT_COLOR = "#e8710a"
POWER_COLOR = "#1a73e8"
# The power axis spans at least this much, so the laser's 0.1 mW readback steps (21.9/22.0)
# stay small wiggles instead of filling the chart as spikes.
POWER_MIN_SPAN_MW = 2.0
WGP_COLOR = "#188038"       # temperature plot: waveguide (left axis)
WINDOWS = {"1 min": 60, "10 min": 600, "1 h": 3600, "All": None}
POLL_RATES = {"0.5 Hz": 2.0, "1 Hz": 1.0, "2 Hz": 0.5, "5 Hz": 0.2}
BASE_ALARM_SHUTDOWN_S = 120   # manual: base-plate alarm lasting > 2 min shuts the laser down
RED, AMBER, GREEN = "#c5221f", "#b06000", "#1e8e3e"
STATE_COLORS = {OFF: "#5f6368", RAMPING: "#1a73e8", SETTLING: AMBER, STABLE: GREEN, ALARM: RED}
DISPLAY_COLORS = {"OFF": "#5f6368", "WARMUP": "#1a73e8", "CURRENT": "#9334e6",
                  "SETTLING": AMBER, "STABLE": GREEN, "FAULT": RED}


# --------------------------------------------------------------------------
# Log files
# --------------------------------------------------------------------------

def log_dir() -> Path:
    """'logs' next to the exe (or script); Documents if that isn't writable."""
    base = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
    for d in (base / "logs", Path.home() / "Documents" / "FCD488 Control logs"):
        try:
            d.mkdir(parents=True, exist_ok=True)
            probe = d / ".write_test"
            probe.write_text("ok")
            probe.unlink()
            return d
        except OSError:
            continue
    return Path.cwd()


class SessionLog:
    """Append-only text log usable from any thread."""

    def __init__(self, path: Path):
        self.path = path
        self._f = open(path, "w", encoding="utf-8", buffering=1)
        self._lock = threading.Lock()

    def write(self, line: str) -> None:
        with self._lock:
            if self._f:
                self._f.write(line + "\n")

    def close(self) -> None:
        with self._lock:
            if self._f:
                self._f.close()
                self._f = None


# --------------------------------------------------------------------------
# Worker thread: owns the serial link, polls, runs queued commands
# --------------------------------------------------------------------------

class LaserWorker(QThread):
    connected = Signal(object)                # LaserInfo
    sample = Signal(float, float, float)      # epoch time, current mA, power mW
    status = Signal(object)                   # dict from FCD488.status()
    acked = Signal(str, object)               # action, payload
    console = Signal(str, str)                # text, kind: cmd/reply/warn/error
    closed = Signal(str)                      # reason ("" = normal)

    def __init__(self, make_transport, poll_interval: float, require_identity: bool = False):
        super().__init__()
        self.make_transport = make_transport
        self.require_identity = require_identity
        self.poll_interval = poll_interval
        self.jobs: queue.Queue = queue.Queue()
        self._running = True

    def submit(self, action: str, *args) -> None:
        self.jobs.put((action, args))

    def stop(self) -> None:
        self._running = False

    def run(self) -> None:
        reason = ""
        transport = None
        try:
            transport = self.make_transport()
            laser = FCD488(transport)
            self.connected.emit(laser.init_session(self.require_identity))
            next_fast = next_slow = 0.0
            failures = 0
            while self._running:
                self._drain_jobs(laser)
                now = time.monotonic()
                try:
                    if now >= next_fast:
                        next_fast = now + self.poll_interval
                        self.sample.emit(time.time(), laser.current(), laser.power())
                        failures = 0
                    if now >= next_slow:
                        next_slow = now + SLOW_POLL_S
                        self.status.emit(laser.status())
                except (LinkError, LaserError) as e:
                    failures += 1
                    self.console.emit(f"poll: {e}", "warn")
                    if failures >= MAX_POLL_FAILURES:
                        reason = "Lost contact with the laser (no replies)."
                        break
                self.msleep(10)
            self._drain_jobs(laser)  # e.g. a final LASER_OFF
        except Exception as e:  # serial open failures, no reply at connect, ...
            if "exclusive" in str(e).lower() or "busy" in str(e).lower():
                reason = "The port is in use by another program (another FCD488 Control, " \
                         "a terminal or a bench script). Close it, then connect again."
            else:
                reason = f"{type(e).__name__}: {e}"
        finally:
            if transport is not None:
                try:
                    transport.close()
                except Exception:
                    pass
            self.closed.emit(reason)

    def _drain_jobs(self, laser: FCD488) -> None:
        while True:
            try:
                action, args = self.jobs.get_nowait()
            except queue.Empty:
                return
            try:
                if action == "on":
                    laser.laser_on()
                    self.acked.emit("on", None)
                elif action == "off":
                    laser.laser_off()
                    self.acked.emit("off", None)
                elif action == "mode":
                    laser.set_mode(*args)
                    self.acked.emit("mode", args)
                elif action == "raw":
                    self.console.emit(laser.raw(args[0]) or "(no text)", "reply")
                elif action == "query":
                    reply = laser.raw("QUERY")
                    self.console.emit(reply, "reply")
                    self.console.emit("Decoded (UNVERIFIED: Table 10 scaling, ok=0/bad=1 assumed):\n"
                                      + "\n".join(decode_query(reply)), "info")
            except (LinkError, LaserError) as e:
                self.console.emit(f"{action}: {e}", "error")
                self.acked.emit("failed", action)


# --------------------------------------------------------------------------
# Live chart: diode current (left axis) and output power (right axis)
# --------------------------------------------------------------------------

class LiveChart(QWidget):
    def __init__(self):
        super().__init__()
        self.t: list[float] = []
        self.cur: list[float] = []
        self.pwr: list[float] = []
        self.window_s: float | None = 60
        self.paused = False
        self.cur_max = LaserInfo.cur_limit   # left axis is fixed at 0..Imax (GCL)

        self.plot = pg.PlotWidget(axisItems={"bottom": pg.DateAxisItem()})
        p1 = self.plot.getPlotItem()
        p1.showGrid(x=True, y=True, alpha=0.25)
        p1.setLabel("left", "Diode current (mA)", color=CURRENT_COLOR)
        p1.setLabel("right", "Output power (mW)", color=POWER_COLOR)
        p1.setLabel("bottom", "Time")
        p1.setMouseEnabled(x=False, y=False)   # fixed scales: no mouse zoom/pan
        p1.setMenuEnabled(False)               # its 'View All' would re-autoscale
        p1.hideButtons()                       # the corner 'A' autoscale button
        p1.setClipToView(True)
        p1.setDownsampling(auto=True, mode="peak")
        p1.vb.setAutoVisible(y=True)

        # Second view box for the power trace, sharing the x axis.
        self.vb2 = pg.ViewBox()
        self.vb2.setMouseEnabled(x=False, y=False)
        self.vb2.setMenuEnabled(False)
        self.vb2.setAutoVisible(y=True)
        p1.showAxis("right")
        p1.scene().addItem(self.vb2)
        p1.getAxis("right").linkToView(self.vb2)
        p1.getAxis("right").setGrid(False)  # grid follows the left (current) axis only
        self.vb2.setXLink(p1)
        self.vb2.setLimits(yMin=0)        # power never goes below 0 mW
        self.vb2.disableAutoRange(axis=pg.ViewBox.YAxis)   # ranged in redraw (minimum span)
        p1.vb.sigResized.connect(self._sync_views)

        legend = p1.addLegend(offset=(10, 10))
        self.curve_cur = p1.plot(pen=pg.mkPen(CURRENT_COLOR, width=2),
                                 name="Diode current (mA)")
        self.curve_pwr = pg.PlotDataItem(pen=pg.mkPen(POWER_COLOR, width=2))
        self.curve_pwr.setClipToView(True)
        self.curve_pwr.setDownsampling(auto=True, method="peak")
        self.vb2.addItem(self.curve_pwr)
        legend.addItem(self.curve_pwr, "Output power (mW)")

        self.markers: list[pg.InfiniteLine] = []

        self._build_temp_plot()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.plot, 3)
        layout.addWidget(self.temp_plot, 2)
        self.set_current_max(self.cur_max)

    def _build_temp_plot(self) -> None:
        """Optional plot under the main one: the waveguide temperature and its live setpoint
        (QSP field 2, which follows the laser's warm-up search, power feed-forward and dither;
        GWTS only shows the stored value). Diode and base plate are warned about, not plotted."""
        self.tt: list[float] = []
        self.temps: dict[str, list[float]] = {k: [] for k in ("wgp", "wgp_sp")}
        self.temp_plot = pg.PlotWidget(axisItems={"bottom": pg.DateAxisItem()})
        p = self.temp_plot.getPlotItem()
        p.showGrid(x=True, y=True, alpha=0.25)
        p.setLabel("left", "Waveguide (°C)", color=WGP_COLOR)
        p.setMouseEnabled(x=False, y=False)
        p.setMenuEnabled(False)
        p.hideButtons()
        p.setXLink(self.plot.getPlotItem())
        p.addLegend(offset=(10, 10))
        self.temp_curves = {
            "wgp": p.plot(pen=pg.mkPen(WGP_COLOR, width=2), name="Waveguide", connect="finite"),
            "wgp_sp": p.plot(pen=pg.mkPen(WGP_COLOR, width=1, style=Qt.PenStyle.DashLine),
                             name="Waveguide setpoint (live)", connect="finite"),
        }
        self.temp_plot.hide()

    def set_temps_visible(self, on: bool) -> None:
        self.temp_plot.setVisible(on)

    def add_temps(self, t: float, values: dict) -> None:
        """values: wgp, wgp_sp in °C (None if not read)."""
        self.tt.append(t)
        for key, series in self.temps.items():
            v = values.get(key)
            series.append(np.nan if v is None else v)
        if not self.paused:
            self.redraw()

    def set_current_max(self, ma: float) -> None:
        """Fix the current axis at 0 up to the current limit rounded up to the next 100 mA
        (850 -> 900), so the start-up peak, which reaches ~858 mA, stays in view."""
        self.cur_max = ma
        top = (math.floor(ma / 100) + 1) * 100
        vb = self.plot.getPlotItem().vb
        vb.setLimits(yMin=0)
        vb.disableAutoRange(axis=pg.ViewBox.YAxis)
        vb.setYRange(0, top, padding=0)

    def add_marker(self, t: float, text: str, color: str) -> None:
        line = pg.InfiniteLine(pos=t, angle=90, movable=False,
                               pen=pg.mkPen(color, width=1.5, style=Qt.PenStyle.DashLine),
                               label=text, labelOpts={"position": 0.92, "color": color,
                                                      "fill": (255, 255, 255, 200)})
        self.plot.getPlotItem().addItem(line, ignoreBounds=True)
        self.markers.append(line)

    def _sync_views(self) -> None:
        vb1 = self.plot.getPlotItem().vb
        self.vb2.setGeometry(vb1.sceneBoundingRect())
        self.vb2.linkedViewChanged(vb1, self.vb2.XAxis)

    def add(self, t: float, cur: float, pwr: float) -> None:
        self.t.append(t)
        self.cur.append(cur)
        self.pwr.append(pwr)
        if not self.paused:
            self.redraw()

    def clear(self) -> None:
        self.t.clear()
        self.cur.clear()
        self.pwr.clear()
        self.tt.clear()
        for series in self.temps.values():
            series.clear()
        for m in self.markers:
            self.plot.getPlotItem().removeItem(m)
        self.markers.clear()
        self.set_current_max(self.cur_max)
        self.redraw()

    def set_window(self, seconds: float | None) -> None:
        self.window_s = seconds
        self.redraw()

    def set_paused(self, paused: bool) -> None:
        self.paused = paused
        if not paused:
            self.redraw()

    def redraw(self) -> None:
        t = np.asarray(self.t)
        self.curve_cur.setData(t, np.asarray(self.cur))
        self.curve_pwr.setData(t, np.asarray(self.pwr))
        tt = np.asarray(self.tt)
        for key, curve in self.temp_curves.items():
            curve.setData(tt, np.asarray(self.temps[key], dtype=float))
        if not self.t:
            return
        p1 = self.plot.getPlotItem()
        now = self.t[-1]
        if self.window_s is None:
            p1.setXRange(self.t[0], max(now, self.t[0] + 1), padding=0.01)
        else:
            p1.setXRange(now - self.window_s, now, padding=0)
        self._range_power(t)

    def _range_power(self, t: np.ndarray) -> None:
        """Fit the power axis to the visible data, but never narrower than POWER_MIN_SPAN_MW
        and never below 0 mW."""
        pwr = np.asarray(self.pwr, dtype=float)
        start = t[0] if self.window_s is None else t[-1] - self.window_s
        visible = pwr[(t >= start) & np.isfinite(pwr)]
        if visible.size == 0:
            return
        lo, hi = float(visible.min()), float(visible.max())
        span = max(hi - lo, POWER_MIN_SPAN_MW)
        mid = (lo + hi) / 2
        lo, hi = mid - span / 2, mid + span / 2
        if lo < 0:
            lo, hi = 0.0, hi - lo
        pad = 0.05 * (hi - lo)
        self.vb2.setYRange(max(0.0, lo - pad), hi + pad, padding=0)


# --------------------------------------------------------------------------
# Main window
# --------------------------------------------------------------------------

def big_label(text: str = "—", size: int = 20) -> QLabel:
    lbl = QLabel(text)
    f = QFont()
    f.setPointSize(size)
    f.setBold(True)
    lbl.setFont(f)
    return lbl


def fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    s = int(round(seconds))
    return f"{s // 60}:{s % 60:02d}"


class CriteriaDialog(QDialog):
    """Edit the thresholds used for the Ramping/Settling/Stable indicator."""

    FIELDS = (  # name, label, min, max, step, decimals, suffix
        ("window_s", "Hold time", 5, 900, 5, 0, " s"),
        ("power_band_pct", "Power within setpoint ±", 0.1, 10, 0.1, 1, " %"),
        ("power_noise_pct", "Power noise below", 0.05, 5, 0.05, 2, " % RMS"),
        ("min_output_mw", "Output counts as on above", 0.05, 5, 0.05, 2, " mW"),
    )

    def __init__(self, criteria: StabilityCriteria, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Stability criteria")
        form = QFormLayout(self)
        note = QLabel("The laser is called <b>Stable</b> when all checks hold for the hold time. "
                      "Once stable, the limits loosen ×2 so it doesn't flicker. "
                      "Placeholder values: tune them from a cold-start log.")
        note.setWordWrap(True)
        form.addRow(note)
        self.spins = {}
        for name, label, lo, hi, step, dec, suffix in self.FIELDS:
            spin = QDoubleSpinBox()
            spin.setRange(lo, hi)
            spin.setSingleStep(step)
            spin.setDecimals(dec)
            spin.setSuffix(suffix)
            spin.setValue(getattr(criteria, name))
            self.spins[name] = spin
            form.addRow(label, spin)
        self.slope_check = QCheckBox("Also require diode current trend below")
        self.slope_spin = QDoubleSpinBox()
        self.slope_spin.setRange(0.5, 200)
        self.slope_spin.setSuffix(" mA/min")
        self.slope_spin.setValue(criteria.current_slope_ma_min or 5.0)
        self.slope_check.setChecked(criteria.current_slope_ma_min > 0)
        self.slope_spin.setEnabled(self.slope_check.isChecked())
        self.slope_check.toggled.connect(self.slope_spin.setEnabled)
        self.slope_check.setToolTip("Off by default: the current reading normally wanders "
                                    "while the power servo holds output constant.")
        form.addRow(self.slope_check, self.slope_spin)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                   | QDialogButtonBox.StandardButton.Cancel
                                   | QDialogButtonBox.StandardButton.RestoreDefaults)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.StandardButton.RestoreDefaults).clicked.connect(
            self._defaults)
        form.addRow(buttons)

    def _defaults(self) -> None:
        d = StabilityCriteria()
        for name, spin in self.spins.items():
            spin.setValue(getattr(d, name))
        self.slope_check.setChecked(d.current_slope_ma_min > 0)

    def criteria(self) -> StabilityCriteria:
        c = StabilityCriteria(**{n: s.value() for n, s in self.spins.items()})
        c.current_slope_ma_min = self.slope_spin.value() if self.slope_check.isChecked() else 0.0
        return c


class NoWheelDoubleSpinBox(QDoubleSpinBox):
    """A spin box the mouse wheel can't change: scrolling the panel must never move a
    laser setpoint. The wheel scrolls the panel instead."""

    def wheelEvent(self, event) -> None:
        event.ignore()

    def textFromValue(self, value: float) -> str:
        """No padded zeros: 22 -> '22.0', 21.95 -> '21.95' (decimals() is the maximum)."""
        text = f"{value:.{self.decimals()}f}"
        if "." in text:
            text = text.rstrip("0")
            if text.endswith("."):
                text += "0"
        return text


def port_sort_key(p) -> tuple:
    """USB-serial adapters first, then other ports, each in natural order (COM2 before COM10)."""
    usb = p.vid is not None or "USB" in f"{p.device} {p.description} {p.hwid}".upper()
    natural = [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", p.device)]
    return (not usb, natural)


class MainWindow(QMainWindow):
    def __init__(self, simulator: bool = False):
        super().__init__()
        self.simulator = simulator   # --simulator / --selftest: offer the built-in simulator
        self.setWindowTitle(f"{APP_NAME}  {APP_VERSION}")
        # Fit small laptop screens (e.g. 1920x1080 at 150% scaling) instead of
        # running off the bottom of the screen.
        avail = QApplication.primaryScreen().availableGeometry()
        self.resize(min(1280, avail.width()), min(820, avail.height() - 40))
        self.settings = QSettings("Starlight Photonics", APP_NAME)

        self.worker: LaserWorker | None = None
        self.is_connected = False
        self.sim: SimulatedFCD488 | None = None
        self.info = LaserInfo()
        self.alarms: list[str] = []
        self.last_status: dict = {}
        self.emission: bool | None = None
        self.laser_ready: bool | None = None   # the laser's own warm-up-done flag (GS)
        self.display_state = "OFF"
        self.csv_file = None
        self.csv_writer = None
        self.history: list[str] = []
        self.history_pos = 0
        self._close_after_disconnect = False
        self._auto_connecting = False
        self.shutdown_guard = ShutdownGuard(self, APP_NAME)
        self.shutdown_guard.note.connect(lambda text: self._log(text, "info"))
        self.monitor = HealthMonitor()
        self.tracker = StabilityTracker(self._load_criteria())
        self.console_log: SessionLog | None = None
        self.serial_log: SessionLog | None = None
        self.base_alarm_since: float | None = None   # monotonic time first seen

        self._build_ui()
        self._refresh_ports()
        self._set_connected(False)

    # ---------------- UI construction ----------------
    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.addLayout(self._build_connection_bar())
        self.banner = QLabel()
        self.banner.setWordWrap(True)
        self.banner.setTextFormat(Qt.TextFormat.RichText)
        self.banner.setFrameShape(QFrame.Shape.StyledPanel)
        self.banner.hide()
        root.addWidget(self.banner)
        self.banner_timer = QTimer(self)
        self.banner_timer.timeout.connect(self._refresh_alerts)
        self.banner_timer.start(1000)

        split = QSplitter(Qt.Orientation.Horizontal)
        # The left column scrolls, so its height doesn't force the window taller than the screen.
        left = QScrollArea()
        left.setWidget(self._build_left_panel())
        left.setWidgetResizable(True)
        left.setFrameShape(QFrame.Shape.NoFrame)
        left.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        left.setMinimumWidth(320)
        split.addWidget(left)

        right = QSplitter(Qt.Orientation.Vertical)
        right.addWidget(self._build_chart_panel())
        right.addWidget(self._build_console())
        right.setSizes([560, 180])
        split.addWidget(right)
        split.setSizes([320, 960])
        root.addWidget(split, 1)

        self._build_sim_menu()
        settings_menu = self.menuBar().addMenu("S&ettings")
        crit = QAction("Stability criteria…", self)
        crit.triggered.connect(self._edit_criteria)
        settings_menu.addAction(crit)
        open_logs = QAction("Open log folder", self)
        open_logs.triggered.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(log_dir()))))
        settings_menu.addAction(open_logs)
        self.auto_connect_action = QAction("Connect at startup to the last port", self)
        self.auto_connect_action.setCheckable(True)
        self.auto_connect_action.setChecked(
            str(self.settings.value("auto_connect", "true")).lower() == "true")
        self.auto_connect_action.toggled.connect(
            lambda on: self.settings.setValue("auto_connect", "true" if on else "false"))
        settings_menu.addAction(self.auto_connect_action)
        help_menu = self.menuBar().addMenu("&Help")
        about = QAction(f"About {APP_NAME}…", self)
        about.triggered.connect(self._about)
        help_menu.addAction(about)
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, self._laser_off,
                  context=Qt.ShortcutContext.ApplicationShortcut)

    def _build_connection_bar(self) -> QHBoxLayout:
        bar = QHBoxLayout()
        self.port_combo = QComboBox()
        self.port_combo.setMinimumWidth(260)
        refresh = QPushButton("↻")
        refresh.setToolTip("Rescan serial ports")
        refresh.setFixedWidth(32)
        refresh.clicked.connect(self._refresh_ports)
        self.find_btn = QPushButton("Find laser")
        self.find_btn.setToolTip("Ask each USB-serial port 'GV' (read the firmware version) and "
                                 "pick the one where an FCD488 answers. Sends nothing else and "
                                 "never turns a laser on.")
        self.find_btn.clicked.connect(self._find_laser)
        self.baud_combo = QComboBox()
        for b in BAUD_RATES:
            self.baud_combo.addItem(str(b), b)
        self.baud_combo.setCurrentText(str(self.settings.value("baud", DEFAULT_BAUD)))
        self.connect_btn = QPushButton("Connect")
        self.connect_btn.setMinimumWidth(110)
        self.connect_btn.clicked.connect(self._toggle_connection)
        self.link_label = QLabel()

        for w in (QLabel("Port"), self.port_combo, refresh, self.find_btn, QLabel("Baud"),
                  self.baud_combo, self.connect_btn):
            bar.addWidget(w)
        bar.addSpacing(16)
        bar.addWidget(self.link_label, 1)
        return bar

    def _build_left_panel(self) -> QWidget:
        panel = QWidget()
        panel.setMinimumWidth(300)
        col = QVBoxLayout(panel)
        col.setContentsMargins(0, 0, 0, 0)

        # Laser: ON/OFF buttons (the one matching the laser is highlighted) and the state
        g = QGroupBox()    # untitled: laser
        v = QVBoxLayout(g)
        row = QHBoxLayout()
        self.on_btn = QPushButton("LASER ON")
        self.off_btn = QPushButton("LASER OFF  (Esc)")
        for b in (self.on_btn, self.off_btn):
            b.setMinimumHeight(48)
            row.addWidget(b, 1)
        self.on_btn.clicked.connect(self._laser_on)
        self.off_btn.clicked.connect(self._laser_off)
        v.addLayout(row)
        state_row = QHBoxLayout()
        state_row.addWidget(QLabel("State"))
        self.state_chip = QLabel("—")
        self.state_chip.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.state_chip.setMinimumWidth(110)
        state_row.addWidget(self.state_chip)
        state_row.addStretch(1)
        v.addLayout(state_row)
        col.addWidget(g)

        # Mode and setpoint
        g = QGroupBox()    # untitled: mode and setpoint
        f = QFormLayout(g)
        mode_row = QHBoxLayout()
        self.power_radio = QRadioButton("Power (constant power)")
        self.current_radio = QRadioButton("Current")
        self.power_radio.setChecked(True)
        self.mode_group = QButtonGroup(self)
        self.mode_group.addButton(self.power_radio)
        self.mode_group.addButton(self.current_radio)
        self.power_radio.toggled.connect(self._mode_radio_changed)
        mode_row.addWidget(self.power_radio)
        mode_row.addWidget(self.current_radio)
        f.addRow(mode_row)
        sp_row = QHBoxLayout()
        self.setpoint_spin = NoWheelDoubleSpinBox()
        self.setpoint_spin.setDecimals(1)
        self.setpoint_spin.setKeyboardTracking(False)
        self.apply_btn = QPushButton("Apply")
        self.apply_btn.clicked.connect(self._apply_setpoint)
        sp_row.addWidget(self.setpoint_spin, 1)
        sp_row.addWidget(self.apply_btn)
        self.setpoint_title = QLabel("Setpoint (mW)")
        f.addRow(self.setpoint_title, sp_row)
        col.addWidget(g)

        # Readouts
        g = QGroupBox()    # untitled: readouts
        f = QFormLayout(g)
        self.cur_label = big_label()
        self.cur_label.setStyleSheet(f"color:{CURRENT_COLOR}")
        self.pwr_label = big_label()
        self.pwr_label.setStyleSheet(f"color:{POWER_COLOR}")
        f.addRow("Diode current", self.cur_label)
        f.addRow("Output power", self.pwr_label)
        col.addWidget(g)

        # Status
        g = QGroupBox()    # untitled: status
        f = QFormLayout(g)
        self.status_labels = {}
        for key, title in (("base_temp", "Base plate"), ("ld_temp", "Diode temp"),
                           ("wgp_temp", "Waveguide temp"), ("ld_tec", "Diode TEC"),
                           ("wgp_tec", "Waveguide TEC"), ("interlock", "Interlock"),
                           ("alarms", "Alarms"), ("warnings", "Warnings"),
                           ("hours", "Operating time"), ("version", "Firmware")):
            lbl = QLabel("—")
            lbl.setWordWrap(True)
            lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.status_labels[key] = lbl
            f.addRow(title, lbl)
        col.addWidget(g)
        col.addStretch(1)
        self._mode_radio_changed()
        return panel

    def _build_chart_panel(self) -> QWidget:
        panel = QWidget()
        v = QVBoxLayout(panel)
        v.setContentsMargins(0, 0, 0, 0)
        self.chart = LiveChart()
        v.addWidget(self.chart, 1)

        row = QHBoxLayout()
        row.addWidget(QLabel("Window"))
        self.window_combo = QComboBox()
        self.window_combo.addItems(list(WINDOWS))
        self.window_combo.currentTextChanged.connect(self._window_changed)
        saved = str(self.settings.value("window", "1 min"))
        self.window_combo.setCurrentText(saved if saved in WINDOWS else "1 min")
        row.addWidget(self.window_combo)
        row.addWidget(QLabel("Poll"))
        self.poll_combo = QComboBox()
        self.poll_combo.addItems(list(POLL_RATES))
        self.poll_combo.setCurrentText(self.settings.value("poll", "2 Hz"))
        self.poll_combo.currentTextChanged.connect(self._poll_changed)
        row.addWidget(self.poll_combo)
        self.pause_btn = QPushButton("Pause")
        self.pause_btn.setCheckable(True)
        self.pause_btn.toggled.connect(self._pause_toggled)
        clear_btn = QPushButton("Clear")
        clear_btn.clicked.connect(self.chart.clear)
        self.log_btn = QPushButton("Log to CSV…")
        self.log_btn.setCheckable(True)
        self.log_btn.toggled.connect(self._log_toggled)
        png_btn = QPushButton("Save PNG…")
        png_btn.clicked.connect(self._save_png)
        self.temps_check = QCheckBox("Show waveguide temperature")
        self.temps_check.setToolTip("Plot the waveguide temperature and its live setpoint under "
                                    "the chart, on the same time axis. Diode and base-plate "
                                    "temperatures are watched and warned about, not plotted.")
        self.temps_check.toggled.connect(self._temps_toggled)
        self.temps_check.setChecked(str(self.settings.value("show_temps", "false")).lower() == "true")
        row.addWidget(self.temps_check)
        row.addStretch(1)
        for b in (self.pause_btn, clear_btn, self.log_btn, png_btn):
            row.addWidget(b)
        v.addLayout(row)
        return panel

    def _build_console(self) -> QWidget:
        g = QGroupBox("Console")
        v = QVBoxLayout(g)
        self.console_out = QPlainTextEdit()
        self.console_out.setReadOnly(True)
        self.console_out.setMaximumBlockCount(2000)
        mono = QFont("Consolas")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        self.console_out.setFont(mono)
        v.addWidget(self.console_out, 1)
        row = QHBoxLayout()
        self.console_in = QLineEdit()
        self.console_in.setFont(mono)
        self.console_in.setPlaceholderText("Raw command, e.g. GA, GET_OP_HOUR, HELP  (↑/↓ history)")
        self.console_in.returnPressed.connect(self._send_raw)
        self.console_in.installEventFilter(self)
        self.send_btn = QPushButton("Send")
        self.send_btn.clicked.connect(self._send_raw)
        self.query_btn = QPushButton("Capture QUERY")
        self.query_btn.setToolTip("Send QUERY and show Table 10 decoded (unverified scaling)")
        self.query_btn.clicked.connect(self._capture_query)
        row.addWidget(self.console_in, 1)
        row.addWidget(self.send_btn)
        row.addWidget(self.query_btn)
        v.addLayout(row)
        return g

    def _build_sim_menu(self) -> None:
        menu = self.menuBar().addMenu("&Simulator")
        self.sim_interlock = QAction("Interlock closed", self, checkable=True, checked=True)
        self.sim_interlock.toggled.connect(
            lambda on: self.sim and setattr(self.sim, "interlock_closed", on))
        self.sim_basetemp = QAction("Base-plate temperature alarm", self, checkable=True)
        self.sim_basetemp.toggled.connect(
            lambda on: self.sim and setattr(self.sim, "base_temp_alarm", on))
        self.sim_basewarm = QAction("Base plate warm (41 °C, no alarm)", self, checkable=True)
        self.sim_basewarm.toggled.connect(
            lambda on: self.sim and setattr(self.sim, "base_temp_c", 41.0 if on else 31.5))
        self.sim_neg5v = QAction("-5 V supply alarm", self, checkable=True)
        self.sim_neg5v.toggled.connect(
            lambda on: self.sim and setattr(self.sim, "neg5v_alarm", on))
        self.sim_weak = QAction("Weak diode (can't reach 20 mW)", self, checkable=True)
        self.sim_weak.toggled.connect(
            lambda on: self.sim and setattr(self.sim, "weak_diode", on))
        restart = QAction("Restart warm-up", self)
        restart.triggered.connect(lambda: self.sim and setattr(self.sim, "_t0", time.monotonic()))
        for a in (self.sim_interlock, self.sim_basetemp, self.sim_basewarm, self.sim_neg5v,
                  self.sim_weak):
            menu.addAction(a)
        menu.addSeparator()
        menu.addAction(restart)
        self.sim_menu = menu
        menu.menuAction().setVisible(self.simulator)

    # ---------------- connection ----------------
    def _refresh_ports(self) -> None:
        current = self.port_combo.currentData() or self.settings.value("port", "")
        self.port_combo.clear()
        try:
            from serial.tools import list_ports
            for p in sorted(list_ports.comports(), key=port_sort_key):
                if p.description == "n/a":
                    continue    # Linux placeholder ttyS0..31 with no hardware behind them
                self.port_combo.addItem(f"{p.device} – {p.description}", p.device)
        except ImportError:
            pass
        if self.simulator:
            self.port_combo.addItem("Simulator (no hardware)", SIM_PORT)
        if self.port_combo.count() == 0:
            self.port_combo.addItem("No serial ports found: plug in the adapter, then ↻", None)
        idx = self.port_combo.findData(current)
        self.port_combo.setCurrentIndex(max(idx, 0))

    def auto_connect(self) -> None:
        """At startup: connect to the last port used, if it is present and the setting is on.
        Identity is required (GV must answer 'Ver x.xx') and a failure is not retried."""
        if not self.auto_connect_action.isChecked() or self.worker:
            return
        last = self.settings.value("port", "")
        if not last or last == SIM_PORT or self.port_combo.findData(last) < 0:
            return
        self.port_combo.setCurrentIndex(self.port_combo.findData(last))
        self._connect(auto=True)

    def _find_laser(self) -> None:
        """Probe the USB-serial ports with GV only; select the one(s) that answer."""
        if self.worker:
            return
        self._refresh_ports()
        try:
            from serial.tools import list_ports
            ports = [p for p in sorted(list_ports.comports(), key=port_sort_key)
                     if port_sort_key(p)[0] is False]          # USB-serial adapters only
        except ImportError:
            ports = []
        baud = self.baud_combo.currentData()
        self._log(f"Find laser: asking {len(ports)} USB-serial port(s) 'GV' at {baud} baud",
                  "info")
        found = []
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            for p in ports:
                QApplication.processEvents()
                version = probe_port(p.device, baud)
                self._log(f"  {p.device}: {version or 'no FCD488 reply'}", "info")
                if version:
                    found.append(p.device)
        finally:
            QApplication.restoreOverrideCursor()
        if not found:
            QMessageBox.information(self, APP_NAME, "No FCD488 answered on any USB-serial port.\n\n"
                                    "Check the laser is powered, the cable and the baud rate "
                                    f"({baud}).")
            return
        self.port_combo.setCurrentIndex(self.port_combo.findData(found[0]))
        if len(found) == 1:
            self._connect()
        else:
            self._log(f"FCD488s on {', '.join(found)}: pick one in the port list, then Connect",
                      "info")

    def _toggle_connection(self) -> None:
        if self.worker:
            self._disconnect()
        else:
            self._connect()

    def _connect(self, auto: bool = False) -> None:
        port = self.port_combo.currentData()
        self._auto_connecting = auto
        if not port:
            QMessageBox.information(self, APP_NAME, "No serial port found. Plug in the "
                                    "USB-serial adapter, then press ↻ next to the port list.")
            return
        baud = self.baud_combo.currentData()
        self.settings.setValue("port", port)
        self.settings.setValue("baud", baud)
        self._open_session_logs(port, baud)
        trace = self.serial_log.write
        if port == SIM_PORT:
            self.sim = SimulatedFCD488(interlock_closed=self.sim_interlock.isChecked(),
                                       base_temp_alarm=self.sim_basetemp.isChecked(),
                                       base_temp_c=41.0 if self.sim_basewarm.isChecked() else 31.5,
                                       neg5v_alarm=self.sim_neg5v.isChecked(),
                                       weak_diode=self.sim_weak.isChecked())
            sim = self.sim
            make = lambda: SimTransport(sim, trace=trace)
        else:
            self.sim = None
            make = lambda: SerialTransport(port, baud, trace=trace)
        self.worker = LaserWorker(make, POLL_RATES[self.poll_combo.currentText()],
                                  require_identity=auto)
        self.worker.connected.connect(self._on_connected)
        self.worker.sample.connect(self._on_sample)
        self.worker.status.connect(self._on_status)
        self.worker.acked.connect(self._on_acked)
        self.worker.console.connect(self._log)
        self.worker.closed.connect(self._on_closed)
        self.connect_btn.setEnabled(False)
        self.link_label.setText(f"Connecting to {port}…")
        self._log(f"{'Auto-connecting' if auto else 'Connecting'} to {port} at {baud} baud", "info")
        self.worker.start()

    def _disconnect(self, turn_off: bool | None = None) -> bool:
        """Returns False if the user cancelled."""
        if not self.worker:
            return True
        if turn_off is None and (self.sim is not None or not self._laser_is_on()):
            turn_off = False    # simulator, or the laser is already off: nothing to ask
        if turn_off is None:
            answer = QMessageBox.question(
                self, APP_NAME, "Turn the laser off before disconnecting?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel)
            if answer == QMessageBox.StandardButton.Cancel:
                return False
            turn_off = answer == QMessageBox.StandardButton.Yes
        if turn_off:
            self.worker.submit("off")
        self.worker.stop()
        self.connect_btn.setEnabled(False)
        return True

    def _on_connected(self, info: LaserInfo) -> None:
        self.info = info
        self._set_connected(True)
        port = self.port_combo.currentText().split(" – ")[0]
        self.link_label.setText(f"● Connected: {port}")
        self.link_label.setStyleSheet("color:#1e8e3e; font-weight:bold")
        self.status_labels["version"].setText(info.version)
        self.status_labels["hours"].setText(info.op_hours)
        self.chart.set_current_max(info.cur_limit)
        self._log(f"Firmware {info.version}; limits {info.cur_limit:g} mA / "
                  f"{info.pwr_limit:g} mW; mode {info.mode}", "info")
        if not info.identified:
            self._log(f"This device answered {info.version!r} to GV, not 'Ver x.xx' like an "
                      "FCD488. Check the port.", "warn")
        self._auto_connecting = False
        # The controls default to power mode: users rarely want current mode, and GM reports
        # current mode while the laser is off even when it then runs in power mode.
        self.power_radio.setChecked(True)
        self._mode_radio_changed()

    def _on_closed(self, reason: str) -> None:
        self.worker = None
        self.sim = None
        self._set_connected(False)
        self._stop_logging()
        if reason and self._auto_connecting:
            # No pop-up at startup: say so and wait for the user.
            self._log(f"Auto-connect failed: {reason}. Not retrying; use Find laser or Connect.",
                      "warn")
            self.link_label.setText("Not connected (no FCD488 answered on the last port)")
            self.link_label.setStyleSheet(f"color:{AMBER}; font-weight:bold")
        elif reason:
            self._log(reason, "error")
            self.link_label.setText("● Disconnected")
            self.link_label.setStyleSheet("color:#c5221f; font-weight:bold")
            QMessageBox.warning(self, APP_NAME, reason)
        else:
            self.link_label.setText("Disconnected")
            self.link_label.setStyleSheet("")
            self._log("Disconnected", "info")
        self._close_session_logs()
        self._auto_connecting = False
        if self._close_after_disconnect:
            self.close()

    def _set_connected(self, on: bool) -> None:
        self.is_connected = on
        self.find_btn.setEnabled(not on)
        self.connect_btn.setEnabled(True)
        self.connect_btn.setText("Disconnect" if on else "Connect")
        for w in (self.port_combo, self.baud_combo):
            w.setEnabled(not on)
        for w in (self.off_btn, self.apply_btn, self.console_in, self.send_btn,
                  self.query_btn):
            w.setEnabled(on)
        self.sim_menu.setEnabled(on and self.sim is not None)
        if not on:
            self.emission = None
            self.alarms = []
            self.laser_ready = None
            self.display_state = "OFF"
            self.status_labels["interlock"].setText("—")
            self.status_labels["interlock"].setStyleSheet("")
            self.monitor.reset()
            self.base_alarm_since = None
            self._refresh_alerts()
            self.tracker.reset()
            self.state_chip.setText("—")
            self.state_chip.setStyleSheet("")
            self.state_chip.setToolTip("")
        self._update_on_button()

    def _laser_is_on(self) -> bool:
        """On if LASER_ON was acknowledged, or (connected mid-run) the diode is drawing current."""
        if self.emission is not None:
            return self.emission
        return self.chart.cur[-1] > 1.0 if self.chart.cur else False

    def _warming_up(self) -> bool:
        """On, and the laser reports warm-up not done (without GS: no output yet)."""
        if not self._laser_is_on():
            return False
        if self.laser_ready is None:
            return self.tracker.state == OFF
        return not self.laser_ready

    def _update_on_button(self) -> None:
        interlock = "INTERLOCK" in self.alarms
        self.on_btn.setEnabled(self.is_connected and not interlock)
        self.on_btn.setToolTip("Interlock open (HD15 pins 1-3)" if interlock else "")
        # While the laser is on, the computer may not shut down, log out or sleep.
        self.shutdown_guard.set_active(self.is_connected and self._laser_is_on())
        # Highlight the button that matches the laser: solid colour with a heavy dark frame.
        # The other keeps its colour, paler, so it still reads as available (Kevin).
        on = self.is_connected and self._laser_is_on()
        for b, color, tint, active in ((self.on_btn, GREEN, "#ceead6", self.is_connected and on),
                                       (self.off_btn, RED, "#fad2cf", self.is_connected and not on)):
            b.setStyleSheet(
                f"QPushButton {{ background:{color}; color:white; font-weight:bold;"
                f" border:4px solid #202124; border-radius:6px; }}" if active else
                f"QPushButton {{ background:{tint}; color:{color}; font-weight:bold;"
                f" border:2px solid {color}; border-radius:6px; }}"
                f" QPushButton:hover {{ background:{color}; color:white; }}"
                " QPushButton:disabled { background:#f1f3f4; color:#9aa0a6; border-color:#dadce0; }")

    # ---------------- worker callbacks ----------------
    def _on_sample(self, t: float, cur: float, pwr: float) -> None:
        self.cur_label.setText(f"{cur:.1f} mA")
        self.pwr_label.setText(f"{pwr:.1f} mW")    # GP reports 0.1 mW (bench 2026-12-14)
        self.chart.add(t, cur, pwr)
        # No power warning during warm-up: the laser steps its own setpoint then (8, 18, 3 mW...)
        self.monitor.update_sample(time.monotonic(), pwr, self.info.mode,
                                   self.info.pwr_setpoint,
                                   self.emission is True and not self._warming_up())
        self._refresh_alerts()
        before = self.tracker.state
        first_stable = self.tracker.time_to_stable is None
        state = self.tracker.update_sample(t, cur, pwr, self.info.mode, self.info.pwr_setpoint)
        if state == STABLE and before != STABLE:
            tts = self.tracker.time_to_stable
            text = f"Stable after {fmt_duration(tts)}" if first_stable else "Stable again"
            self._log(text, "info")    # Console only: chart markers removed (Kevin, 2026-12-15)
        elif before == OFF and state != OFF:
            self.chart.add_marker(t, "Output on", STATE_COLORS[RAMPING])
        self._show_state(t)
        if self.csv_writer:
            s = self.last_status
            self.csv_writer.writerow([
                datetime.fromtimestamp(t).isoformat(timespec="milliseconds"),
                f"{cur:.1f}", f"{pwr:.1f}", self.info.mode,
                self.info.pwr_setpoint if self.info.mode == "P" else self.info.cur_setpoint,
                s.get("base_temp"), s.get("ld_temp"), s.get("wgp_temp"), s.get("wgp_target"),
                " ".join(s.get("alarms", [])),
                "; ".join(w.title for w in self.monitor.active),
                self.display_state, s.get("query_raw"), s.get("gs_raw"), s.get("qsp_raw")])

    def _on_status(self, s: dict) -> None:
        self.last_status = s
        self._update_mode(s.get("mode"), s.get("mode_value"))
        for key in ("ld_temp_sp", "wgp_temp_sp"):     # the laser retunes these while running
            if s.get(key) is not None:
                setattr(self.info, key, s[key])
        # The live waveguide setpoint from QSP; the stored GWTS value if QSP isn't available.
        wgp_sp = s.get("wgp_target") if s.get("wgp_target") is not None else self.info.wgp_temp_sp
        self.chart.add_temps(time.time(), {"wgp": s.get("wgp_temp"), "wgp_sp": wgp_sp})

        def fmt(v, unit, digits=2):
            return "—" if v is None else f"{v:.{digits}f} {unit}"

        lbl = self.status_labels
        lbl["base_temp"].setText(fmt(s["base_temp"], "°C", 1))
        lbl["ld_temp"].setText(f'{fmt(s["ld_temp"], "°C")}  (set {fmt(self.info.ld_temp_sp, "°C")})')
        lbl["wgp_temp"].setText(f'{fmt(s["wgp_temp"], "°C")}  (set {fmt(wgp_sp, "°C")})')
        lbl["ld_tec"].setText(fmt(s["ld_tec"], "mA", 0) + ("  cooling" if (s["ld_tec"] or 0) < 0 else ""))
        lbl["wgp_tec"].setText(fmt(s["wgp_tec"], "mA", 0) + ("  cooling" if (s["wgp_tec"] or 0) < 0 else ""))
        self.alarms = s["alarms"]
        ready = s.get("ready")
        if ready is not None and ready != self.laser_ready and self._laser_is_on():
            self._log("Laser reports warm-up done" if ready else
                      "Laser reports it is warming up", "info")
        self.laser_ready = ready
        if "INTERLOCK" in self.alarms:
            lbl["interlock"].setText("OPEN  (HD15 pins 1-3)")
            lbl["interlock"].setStyleSheet("color:#c5221f; font-weight:bold")
        else:
            lbl["interlock"].setText("Closed")
            lbl["interlock"].setStyleSheet("color:#1e8e3e")
        base_alarm = any(describe_alarm(a).title.startswith("Base-plate") for a in self.alarms)
        if base_alarm and self.base_alarm_since is None:
            self.base_alarm_since = time.monotonic()
        elif not base_alarm:
            self.base_alarm_since = None
        base = s["base_temp"]
        lbl["base_temp"].setStyleSheet(
            f"color:{RED}; font-weight:bold" if base_alarm
            else f"color:{AMBER}; font-weight:bold"
            if base is not None and base >= HealthMonitor.BASE_WARN_C else "")
        self.monitor.update_status(time.monotonic(), s, self.info.ld_temp_sp,
                                   wgp_sp, laser_on=self._laser_is_on())
        self.tracker.update_status(s, self.info.ld_temp_sp, self.info.wgp_temp_sp)
        self._refresh_alerts()
        self._update_on_button()
        if self.is_connected:
            self._show_state(time.time())

    def _refresh_alerts(self) -> None:
        """Alarms/Warnings rows and the banner. Also ticks the base-plate countdown."""
        lbl = self.status_labels
        infos = [describe_alarm(a) for a in self.alarms]
        warnings = self.monitor.active if self.is_connected else []
        if any(i.title.startswith("Base-plate") for i in infos):
            warnings = [w for w in warnings if w.key != "base"]  # the laser's alarm says it already
        if not self.is_connected:
            for key in ("alarms", "warnings"):
                lbl[key].setText("—")
                lbl[key].setStyleSheet("")
                lbl[key].setToolTip("")
        else:
            lbl["alarms"].setText(", ".join(i.title for i in infos) or "none")
            lbl["alarms"].setStyleSheet(f"color:{RED}; font-weight:bold" if infos
                                        else f"color:{GREEN}")
            lbl["alarms"].setToolTip("\n\n".join(f"{i.code}: {i.detail}" for i in infos))
            lbl["warnings"].setText(", ".join(w.title for w in warnings) or "none")
            lbl["warnings"].setStyleSheet(f"color:{AMBER}; font-weight:bold" if warnings
                                          else f"color:{GREEN}")
            lbl["warnings"].setToolTip("\n\n".join(w.detail for w in warnings))

        lines = []
        for i in infos:
            extra = ""
            if i.title.startswith("Base-plate") and self.base_alarm_since is not None:
                left = BASE_ALARM_SHUTDOWN_S - (time.monotonic() - self.base_alarm_since)
                extra = (f" <b>Laser shuts down in about {int(left) // 60}:{int(left) % 60:02d}"
                         " unless the head cools.</b>" if left > 0 else
                         " <b>2-minute limit passed; the laser has probably shut itself down.</b>")
            code = "" if i.title.endswith(f"'{i.code}'") else f" <i>[{i.code}]</i>"
            lines.append(f"<span style='color:{RED}'>&#9632;</span> <b>{i.title}</b>{code}"
                         f"{extra}<br><span style='color:#5f6368'>{i.detail}</span>")
        for w in warnings:
            lines.append(f"<span style='color:{AMBER}'>&#9650;</span> <b>{w.title}</b> "
                         f"(computed by this tool)<br><span style='color:#5f6368'>{w.detail}</span>")
        if not lines:
            self.banner.hide()
            return
        bg, border = ("#fce8e6", RED) if infos else ("#fef7e0", AMBER)
        self.banner.setStyleSheet(f"QLabel {{ background:{bg}; border:2px solid {border};"
                                  f" border-radius:4px; padding:6px; }}")
        self.banner.setText("<br>".join(lines))
        self.banner.show()

    def _on_acked(self, action: str, payload) -> None:
        if action == "on":
            self.emission = True
            if self.laser_ready is not None:
                self.laser_ready = False   # warm-up starts now; the next GS read confirms it
        elif action == "off":
            self.emission = False
        elif action == "mode":
            mode, value = payload
            self.info.mode = mode
            if mode == "P":
                self.info.pwr_setpoint = value
            else:
                self.info.cur_setpoint = value
            self._log(f"Mode set: {'power' if mode == 'P' else 'current'} {value:g} "
                      f"{'mW' if mode == 'P' else 'mA'}", "info")
        if action in ("on", "off"):
            self._update_on_button()
            self._show_state(time.time())

    def _open_session_logs(self, port: str, baud: int) -> None:
        self._close_session_logs()
        d = log_dir()
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        tag = re.sub(r"[^A-Za-z0-9]+", "", port)
        self.console_log = SessionLog(d / f"{stamp}_{tag}_console.log")
        self.serial_log = SessionLog(d / f"{stamp}_{tag}_serial.log")
        header = [f"{APP_NAME} {APP_VERSION}", f"Started {datetime.now().isoformat(timespec='seconds')}",
                  f"Port {port}, {baud} baud, poll {self.poll_combo.currentText()}",
                  f"Line ending sent: {fcd488_protocol.EOL!r}",
                  f"Stability criteria: {self.tracker.criteria}",
                  f"Host: {platform.platform()}, Python {platform.python_version()}", ""]
        for log in (self.console_log, self.serial_log):
            for line in header:
                log.write(line)
        self._log(f"Session logs: {d}", "info")

    def _close_session_logs(self) -> None:
        for log in (self.console_log, self.serial_log):
            if log:
                log.close()
        self.console_log = self.serial_log = None

    def _show_state(self, now: float) -> None:
        """States for the user (Kevin, 2026-12-14):
        FAULT     the laser reports an alarm (GET_ALARM)
        OFF       the laser is off
        WARMUP    on, and the laser reports it is warming up (GS field 15 = 0): TEC warm-up
                  and its stepped start-up (8 -> 18 -> 3 -> 22 mW, with dropouts). Without a
                  GS reply, warm-up lasts until there is output.
        CURRENT   running in current mode (fixed diode current; power isn't regulated or checked)
        SETTLING  warmed up, but the power is outside this tool's limits
        STABLE    the power has been within limits for the hold time"""
        tr = self.tracker
        detail = "; ".join(tr.reasons)
        if self.alarms:
            text = "FAULT"
            detail = "Alarm: " + ", ".join(describe_alarm(a).title for a in self.alarms)
        elif not self._laser_is_on():
            text = "OFF"
            detail = "Laser off"
        elif self._warming_up():
            text = "WARMUP"
            detail = "The laser is running its warm-up and start-up sequence"
        elif self.info.mode == "I":
            text = "CURRENT"
            detail = (f"Current mode, {self.info.cur_setpoint:g} mA: fixed diode current, "
                      "output power not regulated")
        elif tr.state == STABLE:
            text = "STABLE"
            detail = "Output stable (Settings > Stability criteria)"
        else:
            text = "SETTLING"
            if tr.output_since is not None:
                detail = f"{fmt_duration(now - tr.output_since)} since output on · " + detail
        color = DISPLAY_COLORS[text]
        self.display_state = text
        self.state_chip.setText(text)
        self.state_chip.setStyleSheet(f"background:{color}; color:white; font-weight:bold;"
                                      " border-radius:3px; padding:2px 8px;")
        self.state_chip.setToolTip(detail)

    def _load_criteria(self) -> StabilityCriteria:
        c = StabilityCriteria()
        for name in c.__dataclass_fields__:
            value = self.settings.value(f"stability/{name}")
            if value is not None:
                setattr(c, name, float(value))
        return c

    def _edit_criteria(self) -> None:
        dlg = CriteriaDialog(self.tracker.criteria, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.tracker.criteria = dlg.criteria()
            for name, value in vars(self.tracker.criteria).items():
                self.settings.setValue(f"stability/{name}", value)
            self._log("Stability criteria updated", "info")

    def _update_mode(self, mode: str | None, value: float | None) -> None:
        """Track the mode the laser reports (it changes from I to P when the laser starts)."""
        i = self.info
        if mode is None:
            return
        old = (i.mode, i.pwr_setpoint if i.mode == "P" else i.cur_setpoint)
        i.mode = mode
        if value is not None:
            if mode == "P":
                i.pwr_setpoint = value
            else:
                i.cur_setpoint = value
        new = (i.mode, i.pwr_setpoint if i.mode == "P" else i.cur_setpoint)
        if new != old:
            self._log(f"Laser reports {'power' if mode == 'P' else 'current'} mode, "
                      f"{new[1]:g} {'mW' if mode == 'P' else 'mA'}", "info")

    # ---------------- user actions ----------------
    def _laser_on(self) -> None:
        if self.worker and self.on_btn.isEnabled():
            self._log("LASER_ON", "cmd")
            self.worker.submit("on")

    def _laser_off(self) -> None:
        if self.worker:
            self._log("LASER_OFF", "cmd")
            self.worker.submit("off")

    def _mode_radio_changed(self) -> None:
        power = self.power_radio.isChecked()
        i = self.info
        if power:
            self.setpoint_spin.setRange(0.0, i.pwr_limit)
            self.setpoint_spin.setDecimals(2)        # SM P 21.95 accepted (bench 2026-12-15)
            self.setpoint_spin.setSingleStep(0.5)
            self.setpoint_spin.setValue(i.pwr_setpoint)
            self.setpoint_title.setText("Setpoint (mW)")
            self.setpoint_spin.setToolTip(f"0 to {i.pwr_limit:g} mW")
        else:
            max_cur = 0.95 * i.cur_limit
            self.setpoint_spin.setRange(0.0, max_cur)
            self.setpoint_spin.setDecimals(1)
            self.setpoint_spin.setSingleStep(5.0)
            self.setpoint_spin.setValue(i.cur_setpoint)
            self.setpoint_title.setText("Setpoint (mA)")
            self.setpoint_spin.setToolTip(f"0 to {max_cur:g} mA (0.95 × {i.cur_limit:g} mA)")

    def _apply_setpoint(self) -> None:
        if not self.worker:
            return
        mode = "P" if self.power_radio.isChecked() else "I"
        value = round(self.setpoint_spin.value(), 2)
        if mode == "I" and self.info.mode != "I":
            answer = QMessageBox.question(
                self, APP_NAME,
                "Switch to current mode?\n\nCurrent mode drives the pump diode at a fixed "
                f"current ({value:g} mA) with no optical power feedback, so output power "
                "will drift with temperature.")
            if answer != QMessageBox.StandardButton.Yes:
                return
        cmd = f"SET_MODE {mode} {value:g}"
        self._log(cmd, "cmd")
        self.worker.submit("mode", mode, value)

    def _capture_query(self) -> None:
        if self.worker:
            self._log("QUERY", "cmd")
            self.worker.submit("query")

    def _send_raw(self) -> None:
        text = self.console_in.text().strip()
        if not text or not self.worker:
            return
        if text.split()[0].upper() in BLOCKED_COMMANDS:
            self._log(f"{text.split()[0]} (service login) is blocked in this GUI", "warn")
            return
        self.history.append(text)
        self.history_pos = len(self.history)
        self.console_in.clear()
        self._log(text, "cmd")
        self.worker.submit("raw", text)

    def eventFilter(self, obj, event):
        if obj is self.console_in and event.type() == event.Type.KeyPress and self.history:
            if event.key() == Qt.Key.Key_Up:
                self.history_pos = max(self.history_pos - 1, 0)
            elif event.key() == Qt.Key.Key_Down:
                self.history_pos = min(self.history_pos + 1, len(self.history))
            else:
                return super().eventFilter(obj, event)
            self.console_in.setText(self.history[self.history_pos]
                                    if self.history_pos < len(self.history) else "")
            return True
        return super().eventFilter(obj, event)

    def _poll_changed(self, name: str) -> None:
        self.settings.setValue("poll", name)
        if self.worker:
            self.worker.poll_interval = POLL_RATES[name]

    def _pause_toggled(self, paused: bool) -> None:
        self.pause_btn.setText("Resume" if paused else "Pause")
        self.chart.set_paused(paused)

    def _log_toggled(self, on: bool) -> None:
        if not on:
            self._stop_logging()
            return
        default = datetime.now().strftime("FCD488_%Y%m%d_%H%M%S.csv")
        path, _ = QFileDialog.getSaveFileName(
            self, "Log to CSV", str(self.settings.value("log_dir", str(log_dir()))) + "/" + default,
            "CSV files (*.csv)")
        if not path:
            self.log_btn.setChecked(False)
            return
        self.settings.setValue("log_dir", path.rsplit("/", 1)[0])
        self.csv_file = open(path, "w", newline="", buffering=1)
        self.csv_writer = csv.writer(self.csv_file)
        self.csv_writer.writerow(["timestamp", "current_mA", "power_mW", "mode", "setpoint",
                                  "base_temp_C", "diode_temp_C", "wgp_temp_C", "wgp_setpoint_C",
                                  "alarms", "warnings", "state", "query", "gs", "qsp"])
        self.log_btn.setText("Logging… (stop)")
        self._log(f"Logging to {path}", "info")

    def _stop_logging(self) -> None:
        if self.csv_file:
            self.csv_file.close()
            self._log("CSV log closed", "info")
        self.csv_file = self.csv_writer = None
        self.log_btn.blockSignals(True)
        self.log_btn.setChecked(False)
        self.log_btn.blockSignals(False)
        self.log_btn.setText("Log to CSV…")

    def _about(self) -> None:
        from PySide6 import __version__ as pyside_version
        QMessageBox.about(self, f"About {APP_NAME}", f"""
            <h3>{APP_NAME}</h3>
            <p>Version {APP_VERSION}</p>
            <p>Control and live monitoring for JDSU / Lumentum FCD488 488&nbsp;nm lasers
            over RS-232.</p>
            <p>&copy; 2026 {COMPANY}. All rights reserved.<br>
            Support: <a href="mailto:{SUPPORT_EMAIL}">{SUPPORT_EMAIL}</a></p>
            <p><b>Laser safety:</b> the FCD488 is a Class 3B laser product. Follow your laser
            safety procedures and wear suitable eye protection whenever it can emit.</p>
            <p style="color:#5f6368">Not affiliated with or endorsed by JDSU or Lumentum.
            Provided as is, without warranty.</p>
            <p style="color:#5f6368">Developed by {COMPANY} with the help of Claude (Anthropic).<br>
            Built with Python, Qt for Python (PySide6, LGPL&nbsp;v3), pyqtgraph (MIT),
            pySerial (BSD) and NumPy (BSD).</p>
            <p style="color:#5f6368">Python {platform.python_version()},
            PySide6 {pyside_version}, {platform.system()} {platform.release()}</p>""")

    def _window_changed(self, name: str) -> None:
        self.chart.set_window(WINDOWS[name])
        self.settings.setValue("window", name)

    def _temps_toggled(self, on: bool) -> None:
        self.chart.set_temps_visible(on)
        self.settings.setValue("show_temps", "true" if on else "false")

    def _save_png(self) -> None:
        default = datetime.now().strftime("FCD488_chart_%Y%m%d_%H%M%S.png")
        path, _ = QFileDialog.getSaveFileName(self, "Save chart", default, "PNG images (*.png)")
        if path:
            self.chart.grab().save(path)     # includes the temperature plot when shown
            self._log(f"Chart saved to {path}", "info")

    def _log(self, text: str, kind: str = "info") -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        color = {"cmd": "#1a73e8", "reply": "#202124", "warn": "#b06000",
                 "error": "#c5221f", "info": "#5f6368"}.get(kind, "#202124")
        prefix = "&gt; " if kind == "cmd" else ""
        safe = text.replace("&", "&amp;").replace("<", "&lt;")
        # keep leading indentation (HTML would collapse it)
        safe = "<br>".join("&nbsp;" * (len(ln) - len(ln.lstrip(" "))) + ln.lstrip(" ")
                           for ln in safe.split("\n"))
        self.console_out.appendHtml(
            f'<span style="color:#9aa0a6">{stamp}</span> '
            f'<span style="color:{color}">{prefix}{safe}</span>')
        if kind in ("warn", "error"):
            self.statusBar().showMessage(text, 8000)
        if self.console_log:
            tag = {"cmd": "> ", "warn": "WARN ", "error": "ERROR "}.get(kind, "")
            for i, line in enumerate(text.split("\n")):
                self.console_log.write(f"{stamp} {tag if i == 0 else '    '}{line}")

    def closeEvent(self, event) -> None:
        if self.worker:
            if not self._disconnect():
                event.ignore()
                return
            self._close_after_disconnect = True
            event.ignore()  # close once the worker reports it has finished
            return
        self.settings.setValue("poll", self.poll_combo.currentText())
        self.shutdown_guard.set_active(False)
        event.accept()

    def on_session_end(self, manager) -> None:
        """The desktop is logging out or shutting down (Qt commitDataRequest; on Windows
        WM_QUERYENDSESSION). Refuse while the laser is on."""
        if not self.shutdown_guard.active:
            return
        manager.cancel()
        self._log("Shutdown or log-out refused: the laser is on. Turn it off first.", "warn")
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def terminate_safely(self) -> None:
        """The system is terminating the app (SIGTERM/SIGHUP, e.g. a forced log-out):
        turn the laser off on the way out instead of leaving it running unattended."""
        self._log("Closed by the system: turning the laser off", "warn")
        if self.worker:
            self._disconnect(turn_off=True)
            self._close_after_disconnect = True
        else:
            self.close()
        QTimer.singleShot(5000, QApplication.quit)   # don't hang if the laser doesn't answer


def install_session_handlers(app: QApplication, win: MainWindow) -> None:
    """Refuse log-out/shutdown while the laser is on; turn it off if the system kills us."""
    app.commitDataRequest.connect(win.on_session_end)
    for sig in ("SIGTERM", "SIGHUP"):           # SIGHUP doesn't exist on Windows
        if hasattr(signal, sig):
            signal.signal(getattr(signal, sig),
                          lambda *_: QTimer.singleShot(0, win.terminate_safely))


def main() -> None:
    pg.setConfigOptions(antialias=True, background="w", foreground="#202124")
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    win = MainWindow(simulator="--simulator" in sys.argv or "--selftest" in sys.argv)
    win.show()
    install_session_handlers(app, win)
    if "--selftest" in sys.argv:
        run_selftest(win, app)
    elif "--simulator" not in sys.argv:
        QTimer.singleShot(300, win.auto_connect)
    sys.exit(app.exec())


def run_selftest(win: "MainWindow", app: QApplication) -> None:
    """Simulator run that exercises the GUI and logging, then writes a summary and exits."""
    results = []

    def note(msg):
        results.append(f"{datetime.now().strftime('%H:%M:%S')} {msg}")

    def start():
        win.port_combo.setCurrentIndex(win.port_combo.findData(SIM_PORT))
        win._connect()

    def laser_on():
        if not win.sim:
            note("FAIL: simulator did not connect")
            return
        win.sim.warmup_s = 0.0
        win.sim.startup_tau_s = 2.0
        win._laser_on()

    def check():
        note(f"power {win.pwr_label.text()}, current {win.cur_label.text()}, "
             f"state {win.tracker.state}, alarms {win.alarms or 'none'}")
        win._capture_query()

    def finish():
        win._disconnect(turn_off=True)

    def write_summary():
        logs = sorted(log_dir().glob("*_Simulator_*.log"))[-2:]
        ok = win.cur_label.text() != "—" and len(logs) == 2
        note(f"log files: {[f.name for f in logs]}")
        note("RESULT: PASS" if ok else "RESULT: FAIL")
        (log_dir() / "selftest_result.txt").write_text(
            f"{APP_NAME} {APP_VERSION} self-test\n" + "\n".join(results) + "\n", encoding="utf-8")
        app.quit()

    for t, fn in ((300, start), (1500, laser_on), (9000, check), (10500, finish),
                  (12000, write_summary)):
        QTimer.singleShot(t, fn)


if __name__ == "__main__":
    main()
