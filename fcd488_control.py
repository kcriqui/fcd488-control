"""FCD488 Control: a GUI for JDSU / Lumentum FCD488 and FCD488FC 488 nm lasers over RS-232.

Run:  python fcd488_control.py            (or "FCD488 Control.exe")
      ... --selftest   runs the built-in simulator for ~12 s, writes logs, exits
      ... --simulator  adds "Simulator (no hardware)" to the port list, plus a
                       Simulator menu (for development; hidden otherwise)

How it fits together
--------------------
* LaserWorker (a QThread) owns the serial port. It polls current and power at the chosen
  rate and the rest of the status every SLOW_POLL_S, and runs the user's commands from a
  queue between polls, so a console command can never interleave with a poll. It reports
  back through Qt signals, which arrive in the GUI thread.
* MainWindow shows the readings, decides the state shown to the user (_show_state), keeps
  the logs and stops the computer from shutting down while the laser is on.
* The laser itself is described in fcd488_protocol.py (commands, replies, what was learned
  on the bench); alarms, warnings and the Stable check are in fcd488_monitoring.py; the
  chart in fcd488_chart.py; the simulator in fcd488_simulator.py.

Each connection can write a console log and a raw serial trace to the logs folder
(Settings menu; the console log is on by default, the serial trace off).
"""

from __future__ import annotations

import csv
import os
import platform
import queue
import re
import signal
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pyqtgraph as pg
from PySide6.QtCore import QEvent, QSettings, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices, QFont
from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog,
                               QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout,
                               QFrame, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMainWindow,
                               QMessageBox, QPlainTextEdit, QPushButton, QRadioButton,
                               QScrollArea, QSplitter, QVBoxLayout, QWidget)

from fcd488_chart import CURRENT_COLOR, POWER_COLOR, LiveChart
from fcd488_monitoring import (BASE_ALARM_SHUTDOWN_S, OFF, STABLE, HealthMonitor,
                               HealthWarning, StabilityCriteria, StabilityTracker,
                               describe_alarm, is_base_plate_alarm)
from fcd488_protocol import (BAUD_RATES, BLOCKED_COMMANDS, DEFAULT_BAUD, EOL, FCD488,
                             LaserError, LaserInfo, LinkError, SerialTransport, decode_query,
                             probe_port)
from fcd488_simulator import SimTransport, SimulatedFCD488
from shutdown_guard import ShutdownGuard, SuspendWatch

APP_NAME = "FCD488 Control"
APP_VERSION = "1.0.1"
COMPANY = "Starlight Photonics"
SUPPORT_EMAIL = "support@starlightphotonics.com"

SIM_PORT = "Simulator"        # the port list's entry for the built-in simulator
# Status read interval (temperatures, alarms, mode, GS, QSP). A status read is 13 commands
# at 70-100 ms each (bench), about 1.2 s, and current/power polls and LASER OFF wait while
# it runs; every 3 s keeps the link free most of the time.
SLOW_POLL_S = 3.0
# The link counts as lost after this many failed reads in a row, of the current/power poll
# or of the status read (each counted on its own). One timeout is 1 s, so a laser that has
# stopped answering is noticed within about 5-10 s; a single garbled reply is not.
MAX_POLL_FAILURES = 5

# LASER OFF is sent up to this many times until the laser answers OK. Repeating it is
# harmless, and one lost or garbled reply must not leave the laser on.
OFF_ATTEMPTS = 3
OFF_NOT_CONFIRMED = (f"LASER OFF was not acknowledged ({OFF_ATTEMPTS} attempts). "
                     "The laser may still be on.")
# Added to a warning whenever contact ends without a confirmed LASER OFF.
MAKE_SURE_IT_IS_OFF = ("To be sure it is off, switch off its power supply. Opening the interlock "
                       "(HD15 pins 1-3) stops the light too, but the laser comes back on by "
                       "itself when the interlock closes.")
# Windows kills a program about 5 s after telling it the session is ending. Wait less than
# that for the worker to finish its read in progress (up to ~1 s) and send LASER OFF.
SESSION_END_WAIT_MS = 4000
# Windows waits about 2 s for programs when the computer is told to sleep.
SUSPEND_WAIT_S = 1.8

WINDOWS = {"1 min": 60, "10 min": 600, "1 h": 3600, "All": None}     # chart history
POLL_RATES = {"0.5 Hz": 2.0, "1 Hz": 1.0, "2 Hz": 0.5, "5 Hz": 0.2}   # seconds per poll

RED, AMBER, GREEN, GREY = "#c5221f", "#b06000", "#1e8e3e", "#5f6368"
STATE_COLORS = {"OFF": GREY, "WARMUP": "#1a73e8", "CURRENT": "#9334e6",
                "SETTLING": AMBER, "STABLE": GREEN, "FAULT": RED}

# Bench: GC reads 0.0-0.2 mA with the laser off, so "drawing current" means above this.
DRAWING_CURRENT_MA = 1.0

# Shown with the warnings while GET_ALARM can't be read.
ALARMS_UNREAD_WARNING = HealthWarning(
    "alarms", "Alarms could not be read",
    "The laser gave no usable reply to GET_ALARM, so the alarms shown are the last ones "
    "read. Send GA in the Console to see what the laser answers.")


# ==========================================================================================
# Log files
# ==========================================================================================

def log_dir() -> Path:
    """'logs' next to the exe (or script); Documents if that isn't writable."""
    base = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
    for folder in (base / "logs", Path.home() / "Documents" / "FCD488 Control logs"):
        try:
            folder.mkdir(parents=True, exist_ok=True)
            probe = folder / ".write_test"
            probe.write_text("ok")
            probe.unlink()
            return folder
        except OSError:
            continue
    return Path.cwd()


def licenses_dir() -> Path | None:
    """The folder with the licence texts of the software packaged with the program: next
    to the executable, or the copy inside a single-file build. None when run from source."""
    if not getattr(sys, "frozen", False):
        return None
    for base in (Path(sys.executable).parent, Path(getattr(sys, "_MEIPASS", sys.executable))):
        if (base / "licenses" / "THIRD-PARTY-NOTICES.txt").is_file():
            return base / "licenses"
    return None


class SessionLog:
    """An append-only text log that any thread may write to."""

    def __init__(self, path: Path):
        self.path = path
        self._file = open(path, "w", encoding="utf-8", buffering=1)
        self._lock = threading.Lock()

    def write(self, line: str) -> None:
        with self._lock:
            if self._file:
                self._file.write(line + "\n")

    def close(self) -> None:
        with self._lock:
            if self._file:
                self._file.close()
                self._file = None


# ==========================================================================================
# The worker thread: owns the serial link, polls, runs queued commands
# ==========================================================================================

class LaserWorker(QThread):
    connected = Signal(object)                # LaserInfo, once the laser has answered
    # A reading: epoch time, monotonic time, current mA, power mW. Two clocks, because the
    # computer's clock can be set while the program runs (the lab laptop's was 8 h off,
    # then synced): the date and time are for the chart and the CSV, the monotonic time
    # is for everything that measures how long something has lasted.
    sample = Signal(float, float, float, float)
    status = Signal(object)                   # dict from FCD488.read_status()
    acked = Signal(str, object)               # action ("on", "off", "mode", "failed"), payload
    console = Signal(str, str)                # text, kind: cmd / reply / info / warn / error
    closed = Signal(str)                      # why the link closed ("" = normal disconnect)

    def __init__(self, make_transport, poll_interval: float, require_identity: bool = False):
        super().__init__()
        self.make_transport = make_transport    # called in the thread: opens the port
        self.require_identity = require_identity
        self.poll_interval = poll_interval      # may be changed while running
        self.jobs: queue.Queue = queue.Queue()
        self._running = True
        self._off_before_closing = False
        self.off_acknowledged: bool | None = None   # the last LASER OFF: did the laser answer OK?

    def submit(self, action: str, *args) -> None:
        """Queue a job: "on", "off", ("mode", mode, value), ("raw", text) or "query"."""
        self.jobs.put((action, args))

    def stop(self, turn_off: bool = False) -> None:
        """End the session. turn_off: switch the laser off first; if the laser doesn't
        acknowledge that, the session closes with OFF_NOT_CONFIRMED as the reason."""
        self._off_before_closing = turn_off
        self._running = False

    def run(self) -> None:
        reason = ""
        transport = None
        try:
            transport = self.make_transport()
            laser = FCD488(transport)
            self.connected.emit(laser.init_session(self.require_identity))
            next_fast = next_slow = 0.0
            # Failed reads in a row. The two reads are counted separately: with one shared
            # counter, every good current/power poll would wipe out a status read that
            # fails each time, and that would never be noticed.
            failures = {"sample": 0, "status": 0}
            while self._running:
                self._run_jobs(laser)
                now = time.monotonic()
                # The status read goes first when both are due: at 5 Hz the current/power
                # poll is due again as soon as it has finished, and would starve it.
                due = ("status" if now >= next_slow else
                       "sample" if now >= next_fast else None)
                try:
                    if due == "sample":
                        next_fast = now + self.poll_interval
                        self.sample.emit(time.time(), now, laser.read_current(),
                                         laser.read_power())
                    elif due == "status":
                        next_slow = now + SLOW_POLL_S
                        self.status.emit(laser.read_status())
                    if due:
                        failures[due] = 0
                except (LinkError, LaserError) as e:
                    failures[due] += 1
                    self.console.emit(f"{due} read: {e}", "warn")
                    if failures[due] >= MAX_POLL_FAILURES:
                        reason = "Lost contact with the laser (no replies)."
                        break
                # One read per pass, so queued commands (LASER OFF above all) never wait
                # behind both reads.
                if not due:
                    self.msleep(10)
            self._run_jobs(laser)    # whatever was still queued
            if self._off_before_closing and not reason and not self._laser_off(laser):
                reason = OFF_NOT_CONFIRMED
        except Exception as e:       # the port didn't open, no reply at connect, ...
            if "exclusive" in str(e).lower() or "busy" in str(e).lower():
                reason = ("The port is in use by another program (another FCD488 Control, "
                          "a terminal or a bench script). Close it, then connect again.")
            else:
                reason = f"{type(e).__name__}: {e}"
        finally:
            if transport is not None:
                try:
                    transport.close()
                except Exception:
                    pass
            self.closed.emit(reason)

    def _run_jobs(self, laser: FCD488) -> None:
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
                    if not self._laser_off(laser):
                        self.acked.emit("failed", "off")
                elif action == "mode":
                    laser.set_mode(*args)
                    self.acked.emit("mode", args)
                elif action == "raw":
                    self.console.emit(laser.raw(args[0]) or "(no text)", "reply")
                elif action == "query":
                    reply = laser.raw("QUERY")
                    self.console.emit(reply, "reply")
                    self.console.emit("Decoded (UNVERIFIED: Table 10 scaling, ok=0/bad=1 "
                                      "assumed):\n" + "\n".join(decode_query(reply)), "info")
            except (LinkError, LaserError, ValueError) as e:
                # ValueError: a command that can't be sent at all (e.g. text that isn't
                # ASCII). It must only fail that command: if it escaped to run(), the
                # link would close and leave a running laser uncontrolled. A port error
                # (OSError) does end the session.
                self.console.emit(f"{action}: {e}", "error")
                self.acked.emit("failed", action)

    def _laser_off(self, laser: FCD488) -> bool:
        """Send LASER OFF until the laser acknowledges it (OFF_ATTEMPTS at most). True if it
        did; each failed attempt is written to the Console."""
        self.off_acknowledged = False
        for attempt in range(1, OFF_ATTEMPTS + 1):
            try:
                laser.laser_off()
            except (LinkError, LaserError) as e:
                self.console.emit(f"LASER OFF, attempt {attempt} of {OFF_ATTEMPTS}: {e}", "error")
            else:
                self.off_acknowledged = True
                self.acked.emit("off", None)
                return True
        return False


# ==========================================================================================
# Small widgets and helpers
# ==========================================================================================

def big_label(text: str = "—", size: int = 20) -> QLabel:
    label = QLabel(text)
    font = QFont()
    font.setPointSize(size)
    font.setBold(True)
    label.setFont(font)
    return label


def fmt_duration(seconds: float | None) -> str:
    """75 -> '1:15'."""
    if seconds is None:
        return "—"
    s = int(round(seconds))
    return f"{s // 60}:{s % 60:02d}"


def port_sort_key(port) -> tuple:
    """USB-serial adapters first, then other ports, each in natural order (COM2 before COM10)."""
    usb = port.vid is not None or "USB" in f"{port.device} {port.description} {port.hwid}".upper()
    natural = [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", port.device)]
    return (not usb, natural)


class NoWheelDoubleSpinBox(QDoubleSpinBox):
    """A spin box the mouse wheel can't change: scrolling the panel must never move a laser
    setpoint. The wheel scrolls the panel instead."""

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


class CriteriaDialog(QDialog):
    """Settings > Stability criteria: the thresholds for calling the output Stable."""

    FIELDS = (  # attribute, label, min, max, step, decimals, suffix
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
        for name, label, lo, hi, step, decimals, suffix in self.FIELDS:
            spin = QDoubleSpinBox()
            spin.setRange(lo, hi)
            spin.setSingleStep(step)
            spin.setDecimals(decimals)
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
            self._restore_defaults)
        form.addRow(buttons)

    def _restore_defaults(self) -> None:
        defaults = StabilityCriteria()
        for name, spin in self.spins.items():
            spin.setValue(getattr(defaults, name))
        self.slope_check.setChecked(defaults.current_slope_ma_min > 0)

    def criteria(self) -> StabilityCriteria:
        criteria = StabilityCriteria(**{name: spin.value() for name, spin in self.spins.items()})
        criteria.current_slope_ma_min = (self.slope_spin.value() if self.slope_check.isChecked()
                                         else 0.0)
        return criteria


# ==========================================================================================
# The main window
# ==========================================================================================

class MainWindow(QMainWindow):
    def __init__(self, simulator: bool = False):
        super().__init__()
        self.simulator = simulator   # --simulator / --selftest: offer the built-in simulator
        self.setWindowTitle(f"{APP_NAME}  {APP_VERSION}")
        # Fit small laptop screens (e.g. 1920x1080 at 150 % scaling) instead of running off
        # the bottom of the screen.
        available = QApplication.primaryScreen().availableGeometry()
        self.resize(min(1280, available.width()), min(820, available.height() - 40))
        self.settings = QSettings(COMPANY, APP_NAME)

        # The connection
        self.worker: LaserWorker | None = None
        self.is_connected = False
        self.sim: SimulatedFCD488 | None = None
        self._auto_connecting = False
        self._scanning = False                 # Find laser is asking the ports
        self._close_after_disconnect = False   # the window closes once the worker has ended
        self._terminating = False              # the system is closing the app (SIGTERM/SIGHUP)
        # What we know about the laser
        self.info = LaserInfo()
        self.alarms: list[str] = []            # the alarms last read from the laser (GA)
        self.alarms_unread = False             # the latest GA got no usable reply
        self.last_status: dict = {}
        # Whether the laser is switched on (LASER ON given, warm-up included): what the
        # laser last reported, or the last LASER ON / OFF it acknowledged if that is newer.
        # None = not known yet (just connected). See _laser_is_on and _follow_laser_on_off.
        self.switched_on: bool | None = None
        self._on_off_disagreements = 0         # status reads in a row that contradict it
        self.last_current: float | None = None   # the latest diode current reading, mA
        self.warmup_done: bool | None = None   # the laser's own flag (GS run code); None = unknown
        self.display_state = "OFF"             # the state shown to the user (and in the CSV)
        self.base_alarm_since: float | None = None   # monotonic time the alarm was first seen
        self._logged_alerts: set[str] = set()   # alarms/warnings already noted in the Console
        self.monitor = HealthMonitor()
        self.tracker = StabilityTracker(self._load_criteria())
        # Logs and console
        self.csv_file = None
        self.csv_writer = None
        self.console_log: SessionLog | None = None
        self.serial_log: SessionLog | None = None
        self._session: tuple[str, int] | None = None   # (port, baud) while connected
        # Each log is optional (Settings menu). The console log is on by default: small, and
        # it can tell whether an overnight anomaly came from the laser or something else.
        # The serial trace (every byte, ~2 MB/h at 2 Hz) is for debugging this program.
        self.keep_console_log = self._setting_on("console_log", True)
        self.keep_serial_trace = self._setting_on("serial_trace", False)
        self.history: list[str] = []           # console command history (Up / Down)
        self.history_pos = 0
        # While the laser is on, the computer may not shut down, log out or sleep.
        self.shutdown_guard = ShutdownGuard(self, APP_NAME)
        self.shutdown_guard.note.connect(lambda text: self._log(text, "info"))

        self._build_ui()
        self._refresh_ports()
        self._set_connected(False)

    # ======================================================================================
    # Building the window
    # ======================================================================================

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.addLayout(self._build_connection_bar())
        self.banner = QLabel()    # red/amber box listing alarms and warnings
        self.banner.setWordWrap(True)
        self.banner.setTextFormat(Qt.TextFormat.RichText)
        self.banner.setFrameShape(QFrame.Shape.StyledPanel)
        self.banner.hide()
        root.addWidget(self.banner)
        # Ticks the base-plate shutdown countdown. Because it runs Python code every second,
        # it also lets Python's signal handlers run (see install_session_handlers).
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

        self._build_menus()
        # Esc = LASER OFF, see eventFilter. Not a QShortcut: Qt switches a window's
        # shortcuts off while one of its dialogs is open, and Esc must work then too.
        QApplication.instance().installEventFilter(self)

    def _build_menus(self) -> None:
        self._build_sim_menu()
        settings_menu = self.menuBar().addMenu("S&ettings")
        criteria = QAction("Stability criteria…", self)
        criteria.triggered.connect(self._edit_criteria)
        settings_menu.addAction(criteria)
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
        settings_menu.addSeparator()
        self.console_log_action = QAction("Keep a console log", self, checkable=True,
                                          checked=self.keep_console_log)
        self.console_log_action.setToolTip("A text log of everything shown in the Console, "
                                           "one file per connection.")
        self.console_log_action.toggled.connect(lambda on: self._log_option_toggled("console", on))
        self.serial_trace_action = QAction("Keep a serial trace (for debugging)", self,
                                           checkable=True, checked=self.keep_serial_trace)
        self.serial_trace_action.setToolTip("Every byte sent to and received from the laser, "
                                            "with timing; about 2 MB per hour at 2 Hz.")
        self.serial_trace_action.toggled.connect(lambda on: self._log_option_toggled("serial", on))
        settings_menu.addAction(self.console_log_action)
        settings_menu.addAction(self.serial_trace_action)
        settings_menu.setToolTipsVisible(True)
        help_menu = self.menuBar().addMenu("&Help")
        about = QAction(f"About {APP_NAME}…", self)
        about.triggered.connect(self._about)
        help_menu.addAction(about)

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
        for baud in BAUD_RATES:
            self.baud_combo.addItem(str(baud), baud)
        self.baud_combo.setCurrentText(str(self.settings.value("baud", DEFAULT_BAUD)))
        self.connect_btn = QPushButton("Connect")
        self.connect_btn.setMinimumWidth(110)
        self.connect_btn.clicked.connect(self._toggle_connection)
        self.link_label = QLabel()

        for widget in (QLabel("Port"), self.port_combo, refresh, self.find_btn, QLabel("Baud"),
                       self.baud_combo, self.connect_btn):
            bar.addWidget(widget)
        bar.addSpacing(16)
        bar.addWidget(self.link_label, 1)
        return bar

    def _build_left_panel(self) -> QWidget:
        panel = QWidget()
        panel.setMinimumWidth(300)
        column = QVBoxLayout(panel)
        column.setContentsMargins(0, 0, 0, 0)

        # Laser: ON/OFF buttons (the one matching the laser is highlighted) and the state.
        # The group boxes are untitled to keep the column short.
        box = QGroupBox()
        rows = QVBoxLayout(box)
        buttons = QHBoxLayout()
        self.on_btn = QPushButton("LASER ON")
        self.off_btn = QPushButton("LASER OFF  (Esc)")
        for button in (self.on_btn, self.off_btn):
            button.setMinimumHeight(48)
            buttons.addWidget(button, 1)
        self.on_btn.clicked.connect(self._laser_on)
        self.off_btn.clicked.connect(self._laser_off)
        rows.addLayout(buttons)
        state_row = QHBoxLayout()
        state_row.addWidget(QLabel("State"))
        self.state_chip = QLabel("—")
        self.state_chip.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.state_chip.setMinimumWidth(110)
        state_row.addWidget(self.state_chip)
        state_row.addStretch(1)
        rows.addLayout(state_row)
        column.addWidget(box)

        # Mode and setpoint
        box = QGroupBox()
        form = QFormLayout(box)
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
        form.addRow(mode_row)
        setpoint_row = QHBoxLayout()
        self.setpoint_spin = NoWheelDoubleSpinBox()
        self.setpoint_spin.setDecimals(1)
        self.setpoint_spin.setKeyboardTracking(False)
        self.apply_btn = QPushButton("Apply")
        self.apply_btn.clicked.connect(self._apply_setpoint)
        setpoint_row.addWidget(self.setpoint_spin, 1)
        setpoint_row.addWidget(self.apply_btn)
        self.setpoint_title = QLabel("Setpoint (mW)")
        form.addRow(self.setpoint_title, setpoint_row)
        column.addWidget(box)

        # Readouts
        box = QGroupBox()
        form = QFormLayout(box)
        self.cur_label = big_label()
        self.cur_label.setStyleSheet(f"color:{CURRENT_COLOR}")
        self.pwr_label = big_label()
        self.pwr_label.setStyleSheet(f"color:{POWER_COLOR}")
        form.addRow("Diode current", self.cur_label)
        form.addRow("Output power", self.pwr_label)
        column.addWidget(box)

        # Status
        box = QGroupBox()
        form = QFormLayout(box)
        self.status_labels: dict[str, QLabel] = {}
        for key, title in (("base_temp", "Base plate"), ("ld_temp", "Diode temp"),
                           ("wgp_temp", "Waveguide temp"), ("ld_tec", "Diode TEC"),
                           ("wgp_tec", "Waveguide TEC"), ("interlock", "Interlock"),
                           ("alarms", "Alarms"), ("warnings", "Warnings"),
                           ("hours", "Operating time"), ("version", "Firmware")):
            label = QLabel("—")
            label.setWordWrap(True)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.status_labels[key] = label
            form.addRow(title, label)
        column.addWidget(box)
        column.addStretch(1)
        self._mode_radio_changed()
        return panel

    def _build_chart_panel(self) -> QWidget:
        panel = QWidget()
        rows = QVBoxLayout(panel)
        rows.setContentsMargins(0, 0, 0, 0)
        self.chart = LiveChart(LaserInfo.cur_limit)
        rows.addWidget(self.chart, 1)

        controls = QHBoxLayout()
        controls.addWidget(QLabel("Window"))
        self.window_combo = QComboBox()
        self.window_combo.addItems(list(WINDOWS))
        self.window_combo.currentTextChanged.connect(self._window_changed)
        saved = str(self.settings.value("window", "1 min"))
        self.window_combo.setCurrentText(saved if saved in WINDOWS else "1 min")
        controls.addWidget(self.window_combo)
        controls.addWidget(QLabel("Poll"))
        self.poll_combo = QComboBox()
        self.poll_combo.addItems(list(POLL_RATES))
        self.poll_combo.setCurrentText(self.settings.value("poll", "2 Hz"))
        self.poll_combo.currentTextChanged.connect(self._poll_changed)
        controls.addWidget(self.poll_combo)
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
        self.temps_check.setChecked(
            str(self.settings.value("show_temps", "false")).lower() == "true")
        controls.addWidget(self.temps_check)
        controls.addStretch(1)
        for button in (self.pause_btn, clear_btn, self.log_btn, png_btn):
            controls.addWidget(button)
        rows.addLayout(controls)
        return panel

    def _build_console(self) -> QWidget:
        box = QGroupBox("Console")
        rows = QVBoxLayout(box)
        self.console_out = QPlainTextEdit()
        self.console_out.setReadOnly(True)
        self.console_out.setMaximumBlockCount(2000)
        mono = QFont("Consolas")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        self.console_out.setFont(mono)
        rows.addWidget(self.console_out, 1)
        input_row = QHBoxLayout()
        self.console_in = QLineEdit()
        self.console_in.setFont(mono)
        self.console_in.setPlaceholderText("Raw command, e.g. GA, GET_OP_HOUR, HELP  (↑/↓ history)")
        self.console_in.returnPressed.connect(self._send_raw)    # Up/Down: see eventFilter
        self.send_btn = QPushButton("Send")
        self.send_btn.clicked.connect(self._send_raw)
        self.query_btn = QPushButton("Capture QUERY")
        self.query_btn.setToolTip("Send QUERY and show Table 10 decoded (unverified scaling)")
        self.query_btn.clicked.connect(self._capture_query)
        input_row.addWidget(self.console_in, 1)
        input_row.addWidget(self.send_btn)
        input_row.addWidget(self.query_btn)
        rows.addLayout(input_row)
        return box

    def _build_sim_menu(self) -> None:
        """The Simulator menu (only with --simulator): fault switches for the simulated laser."""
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
        for action in (self.sim_interlock, self.sim_basetemp, self.sim_basewarm, self.sim_neg5v,
                       self.sim_weak):
            menu.addAction(action)
        menu.addSeparator()
        menu.addAction(restart)
        self.sim_menu = menu
        menu.menuAction().setVisible(self.simulator)

    # ======================================================================================
    # Connecting and disconnecting
    # ======================================================================================

    def _refresh_ports(self) -> None:
        current = self.port_combo.currentData() or self.settings.value("port", "")
        self.port_combo.clear()
        try:
            from serial.tools import list_ports
            for port in sorted(list_ports.comports(), key=port_sort_key):
                if port.description == "n/a":
                    continue    # Linux placeholders ttyS0..31 with no hardware behind them
                self.port_combo.addItem(f"{port.device} – {port.description}", port.device)
        except ImportError:
            pass
        if self.simulator:
            self.port_combo.addItem("Simulator (no hardware)", SIM_PORT)
        if self.port_combo.count() == 0:
            self.port_combo.addItem("No serial ports found: plug in the adapter, then ↻", None)
        index = self.port_combo.findData(current)
        self.port_combo.setCurrentIndex(max(index, 0))

    def auto_connect(self) -> None:
        """At startup: connect to the last port used, if it is present and the setting is on.

        Only the last port is tried, never a scan, because opening a port can reset other
        devices (e.g. an Arduino). The laser must answer GV like an FCD488 before anything
        else is sent, and a failure is reported in the console, not retried."""
        if not self.auto_connect_action.isChecked() or self.worker or self._scanning:
            return
        last = self.settings.value("port", "")
        if not last or last == SIM_PORT or self.port_combo.findData(last) < 0:
            return
        self.port_combo.setCurrentIndex(self.port_combo.findData(last))
        self._connect(auto=True)

    def _find_laser(self) -> None:
        """Ask every USB-serial port GV (nothing else); connect if exactly one FCD488 answers.

        The window stays alive during the scan (processEvents), so the connection bar is
        disabled meanwhile: a second click on Find laser or a click on Connect would
        otherwise start a second scan or connection inside this one."""
        if self.worker or self._scanning:
            return
        self._scanning = True
        bar = (self.find_btn, self.connect_btn, self.port_combo, self.baud_combo)
        for widget in bar:
            widget.setEnabled(False)
        try:
            found, baud = self._scan_ports()
        finally:
            self._scanning = False
            for widget in bar:
                widget.setEnabled(True)
        if not found:
            QMessageBox.information(self, APP_NAME, "No FCD488 answered on any USB-serial port."
                                    "\n\nCheck the laser is powered, the cable and the baud "
                                    f"rate ({baud}).")
            return
        self.port_combo.setCurrentIndex(self.port_combo.findData(found[0]))
        if len(found) == 1:
            self._connect()
        else:
            self._log(f"FCD488s on {', '.join(found)}: pick one in the port list, then Connect",
                      "info")

    def _scan_ports(self) -> tuple[list[str], int]:
        """Probe each USB-serial port; returns the ports where an FCD488 answered, and the
        baud rate used."""
        self._refresh_ports()
        try:
            from serial.tools import list_ports
            ports = [p for p in sorted(list_ports.comports(), key=port_sort_key)
                     if port_sort_key(p)[0] is False]     # USB-serial adapters only
        except ImportError:
            ports = []
        baud = self.baud_combo.currentData()
        self._log(f"Find laser: asking {len(ports)} USB-serial port(s) 'GV' at {baud} baud",
                  "info")
        found = []
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            for port in ports:
                QApplication.processEvents()
                version = probe_port(port.device, baud)
                self._log(f"  {port.device}: {version or 'no FCD488 reply'}", "info")
                if version:
                    found.append(port.device)
        finally:
            QApplication.restoreOverrideCursor()
        return found, baud

    def _toggle_connection(self) -> None:
        if self.worker:
            self._disconnect()
        else:
            self._connect()

    def _connect(self, auto: bool = False) -> None:
        if self.worker or self._scanning:
            return    # one connection at a time: a second worker would fight over the port
        port = self.port_combo.currentData()
        self._auto_connecting = auto
        if not port:
            QMessageBox.information(self, APP_NAME, "No serial port found. Plug in the "
                                    "USB-serial adapter, then press ↻ next to the port list.")
            return
        baud = self.baud_combo.currentData()
        if port != SIM_PORT:    # a simulator run must not replace the port auto-connect uses
            self.settings.setValue("port", port)
            self.settings.setValue("baud", baud)
        self._open_session_logs(port, baud)
        trace = self._write_trace
        if port == SIM_PORT:
            self.sim = SimulatedFCD488(interlock_closed=self.sim_interlock.isChecked(),
                                       base_temp_alarm=self.sim_basetemp.isChecked(),
                                       base_temp_c=41.0 if self.sim_basewarm.isChecked() else 31.5,
                                       neg5v_alarm=self.sim_neg5v.isChecked(),
                                       weak_diode=self.sim_weak.isChecked())
            sim = self.sim
            make_transport = lambda: SimTransport(sim, trace=trace)
        else:
            self.sim = None
            make_transport = lambda: SerialTransport(port, baud, trace=trace)
        self.worker = LaserWorker(make_transport, POLL_RATES[self.poll_combo.currentText()],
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
        """Stop the worker, asking first whether to turn the laser off if it is on.
        turn_off: True/False to skip the question. Returns False if the user cancelled."""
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
        self.worker.stop(turn_off=turn_off)
        self.connect_btn.setEnabled(False)
        return True

    def _on_connected(self, info: LaserInfo) -> None:
        self.info = info
        self._set_connected(True)
        port = self.port_combo.currentText().split(" – ")[0]
        self.link_label.setText(f"● Connected: {port}")
        self.link_label.setStyleSheet(f"color:{GREEN}; font-weight:bold")
        self.status_labels["version"].setText(info.version)
        self.status_labels["hours"].setText(info.op_hours)
        self.chart.set_current_max(info.cur_limit)
        self._log(f"Firmware {info.version}; limits {info.cur_limit:g} mA / "
                  f"{info.pwr_limit:g} mW; mode {info.mode}", "info")
        if not info.identified:
            self._log(f"This device answered {info.version!r} to GV, not 'Ver x.xx' like an "
                      "FCD488. Check the port.", "warn")
        self._auto_connecting = False
        # The controls always start on power mode: users rarely want current mode, and
        # (bench, laser 1) GM reports current mode while the laser is off even though it then
        # runs in power mode.
        self.power_radio.setChecked(True)
        self._mode_radio_changed()

    def _on_closed(self, reason: str) -> None:
        """The worker has ended the session. reason: "" for a normal disconnect, else why
        (the port didn't open, contact was lost, LASER OFF wasn't acknowledged)."""
        # If the session ended with an error while the laser was on, nothing has switched
        # it off: say so, because from here on this program can't see or control it.
        left_on = bool(reason) and self._laser_is_on()
        if left_on and reason != OFF_NOT_CONFIRMED:
            reason += " The laser was on and may still be emitting."
        if left_on:
            reason += "\n\n" + MAKE_SURE_IT_IS_OFF
        # "closed" is the last thing the worker's run() does, but its thread may not have
        # ended yet. Wait for it before letting go of the object: Qt aborts the program if
        # a QThread is destroyed while its thread is still running.
        worker, self.worker = self.worker, None
        if worker is not None:
            worker.wait()
        self.sim = None
        self._set_connected(False)
        self._stop_csv_logging()
        if reason and self._auto_connecting:
            # No pop-up at startup: say so and wait for the user.
            self._log(f"Auto-connect failed: {reason}. Not retrying; use Find laser or Connect.",
                      "warn")
            self.link_label.setText("Not connected (no FCD488 answered on the last port)")
            self.link_label.setStyleSheet(f"color:{AMBER}; font-weight:bold")
        elif reason:
            self._log(reason, "error")
            self.link_label.setText("● Disconnected")
            self.link_label.setStyleSheet(f"color:{RED}; font-weight:bold")
            if not self._terminating:    # no pop-up when the system is closing the app
                QMessageBox.warning(self, APP_NAME, reason)
        else:
            self.link_label.setText("Disconnected")
            self.link_label.setStyleSheet("")
            self._log("Disconnected", "info")
        self._close_session_logs()
        self._session = None
        self._auto_connecting = False
        if self._close_after_disconnect:
            self._close_after_disconnect = False
            # After an error the window stays open, so the warning isn't lost and the
            # user can reconnect and try LASER OFF again; unless the system is closing us.
            if not reason or self._terminating:
                self.close()

    def _set_connected(self, on: bool) -> None:
        """Enable/disable the controls for the connection state; forget the laser's state
        on disconnect."""
        self.is_connected = on
        self.find_btn.setEnabled(not on)
        self.connect_btn.setEnabled(True)
        self.connect_btn.setText("Disconnect" if on else "Connect")
        for widget in (self.port_combo, self.baud_combo):
            widget.setEnabled(not on)
        for widget in (self.off_btn, self.apply_btn, self.console_in, self.send_btn,
                       self.query_btn):
            widget.setEnabled(on)
        self.sim_menu.setEnabled(on and self.sim is not None)
        if not on:
            self.switched_on = None
            self._on_off_disagreements = 0
            self.last_current = None
            self.alarms = []
            self.alarms_unread = False
            self.warmup_done = None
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
        self._update_laser_buttons()

    # ======================================================================================
    # The laser's state as shown to the user
    # ======================================================================================

    def _laser_is_on(self) -> bool:
        """Whether the laser is switched on (see self.switched_on). In the moment after
        connecting, before the first status read, or if the laser's status doesn't say:
        on if the diode is drawing current."""
        if self.switched_on is not None:
            return self.switched_on
        return self.last_current is not None and self.last_current > DRAWING_CURRENT_MA

    def _follow_laser_on_off(self, reported: bool | None, interlock_open: bool) -> None:
        """Take on/off from the laser's own status (each status read), so the state shown,
        the shutdown guard and the "turn the laser off?" question stay right when the laser
        was switched without this program knowing: it was already running at connect, LON
        or LOFF was typed in the Console, an OK reply was lost, or the laser shut itself
        down (the manual: a base-plate alarm lasting 2 minutes).

        When the report contradicts a LASER ON / OFF the laser acknowledged, it is believed
        only at the second status read in a row, in case one was taken mid-change. Bench: the
        status follows a command within about 0.1 s.

        Interlock: opening it only pauses the laser, which comes back on by itself when the
        interlock closes, unless LASER OFF is sent first (bench, 2026-12-15). So a paused
        laser counts as on: the shutdown guard stays, and closing the window still asks.
        laser_enabled() knows that from QSP; the check here covers a status read without a
        QSP reply, where the GS run code just says stopped."""
        if interlock_open and self.switched_on and reported is False:
            reported = True
        if reported is None or reported == self.switched_on:
            self._on_off_disagreements = 0
            return
        if self.switched_on is not None:
            self._on_off_disagreements += 1
            if self._on_off_disagreements < 2:
                return
            self._log("The laser reports it is ON, though it was not switched on with the "
                      "LASER ON button" if reported else
                      "The laser reports it is OFF, though it was not switched off here "
                      "(it shut itself down, or was switched off another way)", "warn")
        self.switched_on = reported
        self._on_off_disagreements = 0

    def _warming_up(self) -> bool:
        """On, and the laser reports its warm-up isn't done (GS run code 0; it changes exactly
        when the top rear LED stops blinking). Without a GS reply: until there is output."""
        if not self._laser_is_on():
            return False
        if self.warmup_done is None:
            return self.tracker.state == OFF
        return not self.warmup_done

    def _show_state(self) -> None:
        """Set the state chip. The states, in order of precedence:
        FAULT     the laser reports an alarm (GET_ALARM)
        OFF       the laser is off
        WARMUP    on, and the laser reports it is warming up. This covers the TEC warm-up and
                  its start-up search (8 -> 18 -> 3 mW with the output dropping to 0 between
                  steps, then the setpoint): ~85 s from cold, 4-6 s from a warm restart.
        CURRENT   running in current mode (fixed diode current; power isn't regulated or checked)
        SETTLING  warmed up in power mode, but the output isn't stable yet (StabilityTracker)
        STABLE    the output has stayed within the stability limits for the hold time"""
        tracker = self.tracker
        detail = "; ".join(tracker.reasons)
        if self.alarms:
            state = "FAULT"
            detail = "Alarm: " + ", ".join(describe_alarm(a).title for a in self.alarms)
        elif not self._laser_is_on():
            state = "OFF"
            detail = "Laser off"
        elif self._warming_up():
            state = "WARMUP"
            detail = "The laser is running its warm-up and start-up sequence"
        elif self.info.mode == "I":
            state = "CURRENT"
            detail = (f"Current mode, {self.info.cur_setpoint:g} mA: fixed diode current, "
                      "output power not regulated")
        elif tracker.state == STABLE:
            state = "STABLE"
            detail = "Output stable (Settings > Stability criteria)"
        else:
            state = "SETTLING"
            if tracker.output_since is not None:
                # The tracker's times are monotonic (see LaserWorker.sample).
                since_output = time.monotonic() - tracker.output_since
                detail = f"{fmt_duration(since_output)} since output on · " + detail
        self.display_state = state
        self.state_chip.setText(state)
        self.state_chip.setStyleSheet(f"background:{STATE_COLORS[state]}; color:white;"
                                      " font-weight:bold; border-radius:3px; padding:2px 8px;")
        self.state_chip.setToolTip(detail)

    def _update_laser_buttons(self) -> None:
        """Enable LASER ON unless the interlock is open, highlight the button that matches
        the laser, and switch the shutdown guard on or off with the laser."""
        interlock_open = "INTERLOCK" in self.alarms
        self.on_btn.setEnabled(self.is_connected and not interlock_open)
        self.on_btn.setToolTip("Interlock open (HD15 pins 1-3)" if interlock_open else "")
        on = self.is_connected and self._laser_is_on()
        self.shutdown_guard.set_active(on)
        # The active button: solid colour with a heavy dark frame. The other keeps its colour,
        # paler, so it still reads as available.
        for button, color, tint, active in ((self.on_btn, GREEN, "#ceead6", on),
                                            (self.off_btn, RED, "#fad2cf",
                                             self.is_connected and not on)):
            button.setStyleSheet(
                f"QPushButton {{ background:{color}; color:white; font-weight:bold;"
                f" border:4px solid #202124; border-radius:6px; }}" if active else
                f"QPushButton {{ background:{tint}; color:{color}; font-weight:bold;"
                f" border:2px solid {color}; border-radius:6px; }}"
                f" QPushButton:hover {{ background:{color}; color:white; }}"
                " QPushButton:disabled { background:#f1f3f4; color:#9aa0a6; border-color:#dadce0; }")

    # ======================================================================================
    # Readings from the worker
    # ======================================================================================

    def _on_sample(self, t: float, mono: float, cur: float, pwr: float) -> None:
        """A current/power reading (every poll). t: when it was taken as date and time
        (epoch seconds), for the chart and the CSV. mono: the same moment on the monotonic
        clock, for the warnings and the Stable check, which measure durations: fed the
        date and time, a clock set back 8 h kept Stable "collecting 30 s of data" for 8 h."""
        self.cur_label.setText(f"{cur:.1f} mA")
        self.pwr_label.setText(f"{pwr:.1f} mW")    # GP's resolution is 0.1 mW (bench)
        self.chart.add(t, cur, pwr)
        self.last_current = cur
        # No power warning during warm-up: the laser steps its own setpoint then.
        self.monitor.update_sample(mono, pwr, self.info.mode,
                                   self.info.pwr_setpoint,
                                   self._laser_is_on() and not self._warming_up()
                                   and "INTERLOCK" not in self.alarms)
        self._refresh_alerts()
        was_stable = self.tracker.state == STABLE
        first_time = self.tracker.time_to_stable is None
        state = self.tracker.update_sample(mono, cur, pwr, self.info.mode,
                                           self.info.pwr_setpoint)
        if state == STABLE and not was_stable:
            text = f"Stable after {fmt_duration(self.tracker.time_to_stable)}" if first_time \
                else "Stable again"
            self._log(text, "info")    # in the Console only: the chart has no markers
        self._show_state()
        if self.csv_writer:
            self._write_csv_row(t, cur, pwr)

    def _on_status(self, status: dict) -> None:
        """The slower status read (every SLOW_POLL_S)."""
        self.last_status = status
        self._update_mode(status.get("mode"), status.get("mode_value"))
        for key in ("ld_temp_sp", "wgp_temp_sp"):     # the laser retunes these while running
            if status.get(key) is not None:
                setattr(self.info, key, status[key])
        # The waveguide setpoint to show and compare with: the live target from QSP, or the
        # stored GWTS value if QSP didn't answer.
        wgp_setpoint = (status.get("wgp_target") if status.get("wgp_target") is not None
                        else self.info.wgp_temp_sp)
        self.chart.add_temps(time.time(), {"wgp": status.get("wgp_temp"),
                                           "wgp_sp": wgp_setpoint})
        # A status read without a usable GA reply keeps the alarms last read, and says so
        # (_refresh_alerts): showing "none" would claim something that wasn't checked.
        self.alarms_unread = status["alarms"] is None
        was_interlocked = "INTERLOCK" in self.alarms
        if not self.alarms_unread:
            self.alarms = status["alarms"]
        interlock_open = "INTERLOCK" in self.alarms
        self._follow_laser_on_off(status.get("laser_enabled"), interlock_open)
        if interlock_open != was_interlocked and self._laser_is_on():
            self._log("Interlock open with the laser on: it will start emitting again by itself "
                      "when the interlock closes" if interlock_open else
                      "Interlock closed: the laser turns itself back on", "warn")
        self._show_status_values(status, wgp_setpoint)

        warmup_done = status.get("warmup_done")
        if (warmup_done is not None and warmup_done != self.warmup_done
                and self._laser_is_on()):
            self._log("Laser reports warm-up done" if warmup_done else
                      "Laser reports it is warming up", "info")
        self.warmup_done = warmup_done

        has_base_alarm = any(is_base_plate_alarm(a) for a in self.alarms)
        if has_base_alarm and self.base_alarm_since is None:
            self.base_alarm_since = time.monotonic()    # start the shutdown countdown
        elif not has_base_alarm:
            self.base_alarm_since = None
        base = status["base_temp"]
        self.status_labels["base_temp"].setStyleSheet(
            f"color:{RED}; font-weight:bold" if has_base_alarm
            else f"color:{AMBER}; font-weight:bold"
            if base is not None and base >= HealthMonitor.BASE_WARN_C else "")

        self.monitor.update_status(time.monotonic(), status, self.info.ld_temp_sp,
                                   wgp_setpoint, laser_on=self._laser_is_on())
        self.tracker.update_alarms(self.alarms)
        self._refresh_alerts()
        self._update_laser_buttons()
        if self.is_connected:
            self._show_state()

    def _show_status_values(self, status: dict, wgp_setpoint: float | None) -> None:
        def fmt(value, unit, digits=2):
            return "—" if value is None else f"{value:.{digits}f} {unit}"

        def tec(value):    # a negative TEC current means it is cooling
            return fmt(value, "mA", 0) + ("  cooling" if (value or 0) < 0 else "")

        labels = self.status_labels
        labels["base_temp"].setText(fmt(status["base_temp"], "°C", 1))
        labels["ld_temp"].setText(
            f'{fmt(status["ld_temp"], "°C")}  (set {fmt(self.info.ld_temp_sp, "°C")})')
        labels["wgp_temp"].setText(
            f'{fmt(status["wgp_temp"], "°C")}  (set {fmt(wgp_setpoint, "°C")})')
        labels["ld_tec"].setText(tec(status["ld_tec"]))
        labels["wgp_tec"].setText(tec(status["wgp_tec"]))
        if "INTERLOCK" in self.alarms:
            labels["interlock"].setText("OPEN  (HD15 pins 1-3)")
            labels["interlock"].setStyleSheet(f"color:{RED}; font-weight:bold")
        else:
            labels["interlock"].setText("Closed")
            labels["interlock"].setStyleSheet(f"color:{GREEN}")

    def _update_mode(self, mode: str | None, value: float | None) -> None:
        """Follow the mode and setpoint the laser reports (GM) and log changes.

        Bench: GM changes by itself. Laser 1 answered I (current mode) while off and P once
        running. During a cold warm-up GM reports the setpoint of each start-up stage in
        turn (22 -> 8 -> 18 -> 3 -> 22 mW), so the Console and info.pwr_setpoint show
        those steps: that is what the laser is regulating to at that moment. The power
        warning and the Stable check are held off during warm-up for the same reason."""
        info = self.info
        if mode is None:
            return
        old = (info.mode, info.pwr_setpoint if info.mode == "P" else info.cur_setpoint)
        info.mode = mode
        if value is not None:
            if mode == "P":
                info.pwr_setpoint = value
            else:
                info.cur_setpoint = value
        new = (info.mode, info.pwr_setpoint if info.mode == "P" else info.cur_setpoint)
        if new != old:
            self._log(f"Laser reports {'power' if mode == 'P' else 'current'} mode, "
                      f"{new[1]:g} {'mW' if mode == 'P' else 'mA'}", "info")

    def _on_acked(self, action: str, payload) -> None:
        """The laser acknowledged a control command (or it failed: action "failed", with
        the action that failed as the payload)."""
        if action == "failed" and payload == "off":
            QMessageBox.warning(self, APP_NAME, OFF_NOT_CONFIRMED + " Press LASER OFF again."
                                "\n\n" + MAKE_SURE_IT_IS_OFF)
        if action == "on":
            self.switched_on = True
            self._on_off_disagreements = 0
            if self.warmup_done is not None:
                self.warmup_done = False   # warm-up starts now; the next GS read confirms it
        elif action == "off":
            self.switched_on = False
            self._on_off_disagreements = 0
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
            self._update_laser_buttons()
            self._show_state()

    # ======================================================================================
    # Alarms and warnings
    # ======================================================================================

    def _refresh_alerts(self) -> None:
        """Update the Alarms and Warnings rows and the banner. Runs every second too, to
        tick the base-plate shutdown countdown."""
        alarms = [describe_alarm(a) for a in self.alarms]
        warnings = self.monitor.active if self.is_connected else []
        if any(is_base_plate_alarm(a.code) for a in alarms):
            warnings = [w for w in warnings if w.key != "base"]  # the laser's alarm says it already
        if self.alarms_unread and self.is_connected:
            warnings = [ALARMS_UNREAD_WARNING, *warnings]
        self._show_alert_rows(alarms, warnings)
        self._log_alert_changes(alarms, warnings)

        lines = []
        for alarm in alarms:
            countdown = ""
            if is_base_plate_alarm(alarm.code) and self.base_alarm_since is not None:
                left = BASE_ALARM_SHUTDOWN_S - (time.monotonic() - self.base_alarm_since)
                countdown = (f" <b>Laser shuts down in about {int(left) // 60}:{int(left) % 60:02d}"
                             " unless the head cools.</b>" if left > 0 else
                             " <b>2-minute limit passed; the laser has probably shut itself "
                             "down.</b>")
            code = "" if alarm.title.endswith(f"'{alarm.code}'") else f" <i>[{alarm.code}]</i>"
            lines.append(f"<span style='color:{RED}'>&#9632;</span> <b>{alarm.title}</b>{code}"
                         f"{countdown}<br><span style='color:{GREY}'>{alarm.detail}</span>")
        for warning in warnings:
            lines.append(f"<span style='color:{AMBER}'>&#9650;</span> <b>{warning.title}</b> "
                         f"(computed by this tool)<br><span style='color:{GREY}'>"
                         f"{warning.detail}</span>")
        if not lines:
            self.banner.hide()
            return
        background, border = ("#fce8e6", RED) if alarms else ("#fef7e0", AMBER)
        self.banner.setStyleSheet(f"QLabel {{ background:{background}; border:2px solid {border};"
                                  f" border-radius:4px; padding:6px; }}")
        self.banner.setText("<br>".join(lines))
        self.banner.show()

    def _log_alert_changes(self, alarms: list, warnings: list) -> None:
        """Note each alarm and warning in the Console (and so the console log) when it
        appears and when it clears, so a long unattended run can be reviewed afterwards."""
        current = {f"Alarm: {a.title}" for a in alarms} | {f"Warning: {w.title}" for w in warnings}
        if not self.is_connected:
            self._logged_alerts = set()
            return
        for text in sorted(current - self._logged_alerts):
            self._log(text, "warn")
        for text in sorted(self._logged_alerts - current):
            self._log(f"{text} (cleared)", "info")
        self._logged_alerts = current

    def _show_alert_rows(self, alarms: list, warnings: list) -> None:
        labels = self.status_labels
        if not self.is_connected:
            for key in ("alarms", "warnings"):
                labels[key].setText("—")
                labels[key].setStyleSheet("")
                labels[key].setToolTip("")
            return
        alarm_text = ", ".join(a.title for a in alarms) or "none"
        if self.alarms_unread:
            alarm_text = f"not read (last read: {alarm_text})"
        labels["alarms"].setText(alarm_text)
        labels["alarms"].setStyleSheet(f"color:{RED}; font-weight:bold" if alarms
                                       else f"color:{AMBER}; font-weight:bold"
                                       if self.alarms_unread else f"color:{GREEN}")
        labels["alarms"].setToolTip("\n\n".join(f"{a.code}: {a.detail}" for a in alarms))
        labels["warnings"].setText(", ".join(w.title for w in warnings) or "none")
        labels["warnings"].setStyleSheet(f"color:{AMBER}; font-weight:bold" if warnings
                                         else f"color:{GREEN}")
        labels["warnings"].setToolTip("\n\n".join(w.detail for w in warnings))

    # ======================================================================================
    # User actions
    # ======================================================================================

    def _laser_on(self) -> None:
        if self.worker and self.on_btn.isEnabled():
            self._log("LASER_ON", "cmd")
            self.worker.submit("on")

    def _laser_off(self) -> None:
        """LASER OFF button and Esc (anywhere in the app, see eventFilter)."""
        if self.worker:
            self._log("LASER_OFF", "cmd")
            self.worker.submit("off")

    def _mode_radio_changed(self) -> None:
        """Set up the setpoint box for the selected mode."""
        info = self.info
        spin = self.setpoint_spin
        if self.power_radio.isChecked():
            spin.setRange(0.0, info.pwr_limit)
            spin.setDecimals(2)              # bench: "SM P 21.95" is accepted
            spin.setSingleStep(0.5)
            spin.setValue(info.pwr_setpoint)
            self.setpoint_title.setText("Setpoint (mW)")
            spin.setToolTip(f"0 to {info.pwr_limit:g} mW")
        else:
            max_current = 0.95 * info.cur_limit
            spin.setRange(0.0, max_current)
            spin.setDecimals(1)
            spin.setSingleStep(5.0)
            spin.setValue(info.cur_setpoint)
            self.setpoint_title.setText("Setpoint (mA)")
            spin.setToolTip(f"0 to {max_current:g} mA (0.95 × {info.cur_limit:g} mA)")

    def _apply_setpoint(self) -> None:
        if not self.worker:
            return
        mode = "P" if self.power_radio.isChecked() else "I"
        value = round(self.setpoint_spin.value(), 2)
        # Ask before current mode unless the laser is already running in it (then this only
        # changes the current). The reported mode alone isn't enough: bench, laser 1 reports
        # current mode while off after power-up, yet runs in power mode after LASER ON.
        running_in_current_mode = self.info.mode == "I" and self._laser_is_on()
        if mode == "I" and not running_in_current_mode:
            answer = QMessageBox.question(
                self, APP_NAME,
                "Switch to current mode?\n\nCurrent mode drives the pump diode at a fixed "
                f"current ({value:g} mA) with no optical power feedback, so output power "
                "will drift with temperature.")
            if answer != QMessageBox.StandardButton.Yes:
                return
        self._log(f"SET_MODE {mode} {value:g}", "cmd")
        self.worker.submit("mode", mode, value)

    def _capture_query(self) -> None:
        if self.worker:
            self._log("QUERY", "cmd")
            self.worker.submit("query")

    def _send_raw(self) -> None:
        """Send the console's text as a raw command (BLOCKED_COMMANDS are refused)."""
        text = self.console_in.text().strip()
        if not text or not self.worker:
            return
        name = text.split()[0].upper()
        if name in BLOCKED_COMMANDS:
            self._log(f"{name} is blocked in this program: {BLOCKED_COMMANDS[name]}", "warn")
            return
        odd = sorted({c for c in text if not (c.isascii() and c.isprintable())})
        if odd:
            # Typically a non-breaking space or a typographic character pasted from a
            # document. The text stays in the box so it can be corrected.
            self._log("Not sent: the laser's commands are plain ASCII, and this text contains "
                      + ", ".join(f"{c!r} (U+{ord(c):04X})" for c in odd), "warn")
            return
        self.history.append(text)
        self.history_pos = len(self.history)
        self.console_in.clear()
        self._log(text, "cmd")
        self.worker.submit("raw", text)

    def eventFilter(self, obj, event):
        """Installed on the whole application, for Esc = LASER OFF: in the main window, in
        the Console's input box, and with any of this program's dialogs open (Esc then
        also closes the dialog, as usual). The one place it can't reach is a file dialog
        drawn by the operating system, which gets the keyboard itself.

        An application-wide filter sees one key press several times: at the window, at the
        widget that has the keyboard, and again at each parent the widget passes it up to.
        Only the copy at the widget with the keyboard is acted on (it is the one Qt marks
        "spontaneous" at a widget), so one press sends one LASER OFF.

        Also: Up / Down in the console input step through the command history."""
        if event.type() != QEvent.Type.KeyPress:
            return super().eventFilter(obj, event)
        if event.key() == Qt.Key.Key_Escape:
            if obj.isWidgetType() and event.spontaneous() and not event.isAutoRepeat():
                self._laser_off()
            return super().eventFilter(obj, event)    # Esc still does what it normally does
        if obj is self.console_in and self.history:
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

    def _load_criteria(self) -> StabilityCriteria:
        criteria = StabilityCriteria()
        for name in criteria.__dataclass_fields__:
            value = self.settings.value(f"stability/{name}")
            if value is not None:
                setattr(criteria, name, float(value))
        return criteria

    def _edit_criteria(self) -> None:
        dialog = CriteriaDialog(self.tracker.criteria, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.tracker.criteria = dialog.criteria()
            for name, value in vars(self.tracker.criteria).items():
                self.settings.setValue(f"stability/{name}", value)
            self._log("Stability criteria updated", "info")

    def _about(self) -> None:
        from PySide6 import __version__ as pyside_version
        folder = licenses_dir()
        licences = ("" if folder is None else
                    f'<br>Their licences, and a list of everything packaged with the program, are in the '
                    f'<a href="{QUrl.fromLocalFile(str(folder)).toString()}">licenses folder</a>.')
        QMessageBox.about(self, f"About {APP_NAME}", f"""
            <h3>{APP_NAME}</h3>
            <p>Version {APP_VERSION}</p>
            <p>Control and live monitoring for JDSU / Lumentum FCD488 488&nbsp;nm lasers
            over RS-232.</p>
            <p>&copy; 2026 {COMPANY}. Released under the MIT License.<br>
            Support: <a href="mailto:{SUPPORT_EMAIL}">{SUPPORT_EMAIL}</a></p>
            <p><b>Laser safety:</b> the FCD488 is a Class 3B laser product. Follow your laser
            safety procedures and wear suitable eye protection whenever it can emit.</p>
            <p style="color:{GREY}">Not affiliated with or endorsed by JDSU or Lumentum.
            Provided as is, without warranty.</p>
            <p style="color:{GREY}">Developed by {COMPANY} with the help of Claude (Anthropic).<br>
            Built with Python, Qt for Python (PySide6, LGPL&nbsp;v3), pyqtgraph (MIT),
            pySerial (BSD) and NumPy (BSD).{licences}</p>
            <p style="color:{GREY}">Python {platform.python_version()},
            PySide6 {pyside_version}, {platform.system()} {platform.release()}</p>""")

    # ======================================================================================
    # Logging: the console, the session logs and the CSV
    # ======================================================================================

    def _log(self, text: str, kind: str = "info") -> None:
        """Show a line in the Console (kind: cmd, reply, info, warn, error) and write it to
        the session's console log."""
        stamp = datetime.now().strftime("%H:%M:%S")
        color = {"cmd": "#1a73e8", "reply": "#202124", "warn": AMBER,
                 "error": RED, "info": GREY}.get(kind, "#202124")
        prefix = "&gt; " if kind == "cmd" else ""
        safe = text.replace("&", "&amp;").replace("<", "&lt;")
        # Keep leading indentation (HTML would collapse it).
        safe = "<br>".join("&nbsp;" * (len(line) - len(line.lstrip(" "))) + line.lstrip(" ")
                           for line in safe.split("\n"))
        self.console_out.appendHtml(
            f'<span style="color:#9aa0a6">{stamp}</span> '
            f'<span style="color:{color}">{prefix}{safe}</span>')
        if kind in ("warn", "error"):
            self.statusBar().showMessage(text, 8000)
        if self.console_log:
            tag = {"cmd": "> ", "warn": "WARN ", "error": "ERROR "}.get(kind, "")
            for i, line in enumerate(text.split("\n")):
                self.console_log.write(f"{stamp} {tag if i == 0 else '    '}{line}")

    def _setting_on(self, key: str, default: bool) -> bool:
        return str(self.settings.value(key, "true" if default else "false")).lower() == "true"

    def _open_session_logs(self, port: str, baud: int) -> None:
        """Start the logs that are switched on, for a new connection."""
        self._close_session_logs()
        self._session = (port, baud)
        if self.keep_console_log:
            self._start_log("console")
        if self.keep_serial_trace:
            self._start_log("serial")

    def _start_log(self, kind: str) -> None:
        """Open the console log ("console") or the serial trace ("serial") for the current
        connection. Its name starts with the time it was opened."""
        port, baud = self._session
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        tag = re.sub(r"[^A-Za-z0-9]+", "", port)
        log = SessionLog(log_dir() / f"{stamp}_{tag}_{kind}.log")
        for line in (f"{APP_NAME} {APP_VERSION}",
                     f"Started {datetime.now().isoformat(timespec='seconds')}",
                     f"Port {port}, {baud} baud, poll {self.poll_combo.currentText()}",
                     f"Line ending sent: {EOL!r}",
                     f"Stability criteria: {self.tracker.criteria}",
                     f"Host: {platform.platform()}, Python {platform.python_version()}", ""):
            log.write(line)
        if kind == "console":
            self.console_log = log
        else:
            self.serial_log = log
        self._log(f"{'Console log' if kind == 'console' else 'Serial trace'}: {log.path}", "info")

    def _stop_log(self, kind: str) -> None:
        log = self.console_log if kind == "console" else self.serial_log
        if log is None:
            return
        if kind == "console":
            self.console_log = None
        else:
            self.serial_log = None
        log.close()
        self._log(f"{'Console log' if kind == 'console' else 'Serial trace'} closed", "info")

    def _close_session_logs(self) -> None:
        for log in (self.console_log, self.serial_log):
            if log:
                log.close()
        self.console_log = self.serial_log = None

    def _log_option_toggled(self, kind: str, on: bool) -> None:
        """Settings menu: switching a log on or off takes effect at once if connected."""
        if kind == "console":
            self.keep_console_log = on
            self.settings.setValue("console_log", "true" if on else "false")
        else:
            self.keep_serial_trace = on
            self.settings.setValue("serial_trace", "true" if on else "false")
        if self._session is not None:
            self._start_log(kind) if on else self._stop_log(kind)

    def _write_trace(self, line: str) -> None:
        """The serial trace callback. Called from the worker thread; the trace may be
        switched on or off while connected, so look it up each time."""
        log = self.serial_log
        if log is not None:
            log.write(line)

    CSV_HEADER = ["timestamp", "current_mA", "power_mW", "mode", "setpoint",
                  "base_temp_C", "diode_temp_C", "wgp_temp_C", "wgp_setpoint_C",
                  "alarms", "warnings", "state", "query", "gs", "qsp"]

    def _log_toggled(self, on: bool) -> None:
        if not on:
            self._stop_csv_logging()
            return
        default = datetime.now().strftime("FCD488_%Y%m%d_%H%M%S.csv")
        path, _ = QFileDialog.getSaveFileName(
            self, "Log to CSV", str(self.settings.value("log_dir", str(log_dir()))) + "/" + default,
            "CSV files (*.csv)")
        if not path:
            self.log_btn.setChecked(False)
            return
        try:
            # UTF-8, not the system's code page: a garbled byte in a raw reply is kept as
            # the replacement mark U+FFFD (SerialTransport.transact), and the Windows code
            # page (cp1252) can't write that mark, so the row write failed.
            # Plain "utf-8", not "utf-8-sig": the mark is the only non-ASCII text the file
            # can hold. The byte-order mark would let Excel show it properly (without it
            # Excel shows three odd characters in its place), but a script reading the
            # file would get "﻿timestamp" as the name of the first column.
            self.csv_file = open(path, "w", newline="", encoding="utf-8", buffering=1)
            self.csv_writer = csv.writer(self.csv_file)
            self.csv_writer.writerow(self.CSV_HEADER)
        except OSError as e:     # no permission, a folder that has gone, a full disk, ...
            self._csv_failed(f"The CSV file could not be opened: {e}")
            return
        self.settings.setValue("log_dir", path.rsplit("/", 1)[0])
        self.log_btn.setText("Logging… (stop)")
        self._log(f"Logging to {path}", "info")

    def _write_csv_row(self, t: float, cur: float, pwr: float) -> None:
        """One row per current/power sample; the status columns repeat the latest status
        read. The raw QUERY, GS and QSP replies are kept for later analysis."""
        status = self.last_status
        info = self.info
        try:
            self.csv_writer.writerow([
                datetime.fromtimestamp(t).isoformat(timespec="milliseconds"),
                f"{cur:.1f}", f"{pwr:.1f}", info.mode,
                info.pwr_setpoint if info.mode == "P" else info.cur_setpoint,
                status.get("base_temp"), status.get("ld_temp"), status.get("wgp_temp"),
                status.get("wgp_target"),
                " ".join(self.alarms) + (" (not read)" if self.alarms_unread else ""),
                "; ".join(w.title for w in self.monitor.active),
                self.display_state, status.get("query_raw"), status.get("gs_raw"),
                status.get("qsp_raw")])
        except OSError as e:     # the disk is full, a USB stick was pulled, ...
            self._csv_failed(f"CSV logging stopped, the file could not be written: {e}")

    def _csv_failed(self, message: str) -> None:
        """Opening or writing the CSV failed: stop logging and say so. Left alone, the Log
        button would stay pressed with nothing being recorded, and every later sample
        would fail the same way."""
        self._stop_csv_logging()
        self._log(message, "error")
        QMessageBox.warning(self, APP_NAME, message)

    def _stop_csv_logging(self) -> None:
        if self.csv_file:
            try:
                self.csv_file.close()
            except OSError:      # the last buffered line couldn't be written either
                pass
            self._log("CSV log closed", "info")
        self.csv_file = self.csv_writer = None
        self.log_btn.blockSignals(True)
        self.log_btn.setChecked(False)
        self.log_btn.blockSignals(False)
        self.log_btn.setText("Log to CSV…")

    # ======================================================================================
    # Closing, and the computer shutting down
    # ======================================================================================

    def closeEvent(self, event) -> None:
        if self._scanning:
            event.ignore()        # Find laser is busy (under a second per port): then close
            QTimer.singleShot(200, self.close)
            return
        if self.worker:
            if not self._disconnect():
                event.ignore()    # the user cancelled
                return
            self._close_after_disconnect = True
            event.ignore()        # close once the worker reports it has finished
            return
        self.settings.setValue("poll", self.poll_combo.currentText())
        self.shutdown_guard.set_active(False)
        event.accept()

    def on_session_end(self, manager) -> None:
        """The desktop is logging out or shutting down (Qt's commitDataRequest; on Windows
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
        self._terminating = True
        if self.worker:
            self._disconnect(turn_off=True)
            self._close_after_disconnect = True
        else:
            self.close()
        QTimer.singleShot(5000, self._quit_now)   # don't hang if the laser doesn't answer

    def on_about_to_quit(self) -> None:
        """The application is quitting with the laser link still open. This is how Windows
        ends the program when it shuts down, restarts or signs out regardless (the user
        chose "Restart anyway", or the shutdown was forced): Qt gets WM_ENDSESSION, emits
        aboutToQuit, and the process is killed as soon as this returns, about 5 s at most.
        The event loop no longer runs, so turn the laser off and wait for it right here.
        A normal close never gets here with a worker: the window only closes once the
        worker has finished."""
        worker = self.worker
        if worker is None or self._terminating or not worker.isRunning():
            return
        self._log("Closed by the system: turning the laser off", "warn")
        worker.stop(turn_off=True)
        finished = worker.wait(SESSION_END_WAIT_MS)
        if finished and worker.off_acknowledged:
            self._log("The laser acknowledged LASER OFF", "info")
        else:
            self._log("LASER OFF was not acknowledged in time: the laser may still be on", "error")

    def on_system_suspend(self) -> None:
        """Windows is putting the computer to sleep or into hibernation because the user
        asked for it (Start menu, power button, closing the lid). A program can't refuse
        that; Windows gives it about 2 s. Turn the laser off in that time, so it isn't
        left on with nothing watching it. The session stays open: after waking, the
        program carries on and shows the laser as off."""
        worker = self.worker
        if worker is None or not worker.isRunning() or not self.shutdown_guard.active:
            return
        self._log("The computer is going to sleep: turning the laser off", "warn")
        worker.off_acknowledged = None
        worker.submit("off")
        # The event loop doesn't run while Windows waits for this to return. The worker
        # sends LASER OFF after the read it is in the middle of (up to ~1 s).
        deadline = time.monotonic() + SUSPEND_WAIT_S
        while (worker.off_acknowledged is not True and worker.isRunning()
               and time.monotonic() < deadline):
            time.sleep(0.01)
        if worker.off_acknowledged:
            self._log("The laser acknowledged LASER OFF", "info")
        else:
            self._log("LASER OFF was not acknowledged before the computer went to sleep: "
                      "the laser may still be on", "error")

    def on_system_resume(self) -> None:
        self._log("The computer woke up from sleep", "info")

    def _quit_now(self) -> None:
        """Quit although the worker hasn't finished (only after terminate_safely's 5 s).
        It is told to stop and given a moment, for the reason given in _on_closed."""
        worker = self.worker
        if worker is not None:
            worker.stop()
            worker.wait(2000)
        QApplication.quit()


def install_session_handlers(app: QApplication, window: MainWindow) -> None:
    """Refuse log-out/shutdown while the laser is on; turn it off if the system kills us
    (Linux: SIGTERM/SIGHUP; Windows: WM_ENDSESSION, which Qt turns into aboutToQuit).
    Windows: also turn it off when the computer is put to sleep, which can't be refused.

    Python runs signal handlers only between Python bytecodes, not while Qt's event loop
    waits in C++. The banner timer calls Python every second, so a SIGTERM is handled
    within a second."""
    app.commitDataRequest.connect(window.on_session_end)
    app.aboutToQuit.connect(window.on_about_to_quit)
    if sys.platform == "win32":
        window.suspend_watch = SuspendWatch(window.on_system_suspend, window.on_system_resume)
        app.installNativeEventFilter(window.suspend_watch)
    for name in ("SIGTERM", "SIGHUP"):           # SIGHUP doesn't exist on Windows
        if hasattr(signal, name):
            signal.signal(getattr(signal, name),
                          lambda *_: QTimer.singleShot(0, window.terminate_safely))


# ==========================================================================================
# Start-up and the self-test
# ==========================================================================================

def main() -> None:
    if sys.platform.startswith("linux") and getattr(sys, "frozen", False):
        # A packaged build is started with LD_LIBRARY_PATH pointing at its own copies of
        # system libraries. This process has read it already; the programs it starts (the
        # file manager for "Open logs folder", the shutdown guard's helper) must not get
        # it, or they load our libraries in place of the system's.
        before = os.environ.get("LD_LIBRARY_PATH_ORIG")
        if before is None:
            os.environ.pop("LD_LIBRARY_PATH", None)
        else:
            os.environ["LD_LIBRARY_PATH"] = before
    pg.setConfigOptions(antialias=True, background="w", foreground="#202124")
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    window = MainWindow(simulator="--simulator" in sys.argv or "--selftest" in sys.argv)
    window.show()
    install_session_handlers(app, window)
    if "--selftest" in sys.argv:
        run_selftest(window, app)
    elif "--simulator" not in sys.argv:
        QTimer.singleShot(300, window.auto_connect)
    sys.exit(app.exec())


def run_selftest(window: MainWindow, app: QApplication) -> None:
    """A ~12 s simulator run that exercises the GUI and logging, then writes
    logs/selftest_result.txt (PASS/FAIL, with each check) and exits; the exit code is 0
    for PASS and 1 for FAIL. A quick check that a build works on a new PC.

    It passes only on what this run did: the simulated laser came on and gave output, the
    GUI showed that, the laser was switched off at the end, and this run's own two log
    files hold the commands. (It used to pass on any two Simulator logs in the folder,
    which could be an earlier run's, and whether or not LASER ON had worked.)"""
    results = []
    failures = []
    run = {}     # what later steps need from earlier ones: the simulator, the log files

    def note(message):
        results.append(f"{datetime.now().strftime('%H:%M:%S')} {message}")

    def expect(ok, what):
        note(("ok    " if ok else "FAIL  ") + what)
        if not ok:
            failures.append(what)

    def connect():
        # The self-test always writes both logs (it checks them), without changing the
        # saved settings.
        window.keep_console_log = window.keep_serial_trace = True
        window.port_combo.setCurrentIndex(window.port_combo.findData(SIM_PORT))
        window._connect()

    def laser_on():
        run["sim"] = window.sim          # the window forgets it at disconnect
        expect(window.sim is not None and window.is_connected, "connected to the simulator")
        if window.sim:
            window.sim.warmup_s = 0.0
            window.sim.startup_tau_s = 2.0
            window._laser_on()

    def check():
        sim = run["sim"]
        power = window.chart.pwr.values[-1] if len(window.chart.pwr) else 0.0
        note(f"power {window.pwr_label.text()}, current {window.cur_label.text()}, "
             f"state {window.display_state}, alarms {window.alarms or 'none'}")
        expect(sim is not None and sim.on, "the simulated laser is switched on")
        expect(window.switched_on is True, "the GUI read back that the laser is on")
        # 7.5 s after LASER ON the simulator is at 97 % of its setpoint; half of it is
        # asked for, so a slow PC doesn't fail the test.
        expect(power >= 0.5 * window.info.pwr_setpoint,
               f"output power read: at least half the {window.info.pwr_setpoint:g} mW setpoint")
        expect(window.display_state in ("SETTLING", "STABLE"),
               "the state shown is SETTLING or STABLE")
        expect(not window.alarms, "no alarms")
        run["logs"] = [log.path for log in (window.console_log, window.serial_log) if log]
        window._capture_query()

    def finish():
        window._disconnect(turn_off=True)

    def write_summary():
        sim = run.get("sim")
        expect(window.worker is None, "disconnected")
        expect(sim is not None and not sim.on, "the simulated laser was switched off")
        logs = run.get("logs", [])
        note(f"log files: {[f.name for f in logs]}")
        texts = [f.read_text(encoding="utf-8") if f.exists() else "" for f in logs]
        expect(len(logs) == 2, "this run opened a console log and a serial trace")
        if len(logs) == 2:
            console, trace = texts
            expect("> LASER_ON" in console and "> QUERY" in console,
                   "the console log holds this run's LASER_ON and QUERY")
            expect("TX b'LON" in trace and "TX b'LOFF" in trace,
                   "the serial trace holds this run's LON and LOFF")
        note("RESULT: FAIL" if failures else "RESULT: PASS")
        (log_dir() / "selftest_result.txt").write_text(
            f"{APP_NAME} {APP_VERSION} self-test\n" + "\n".join(results) + "\n", encoding="utf-8")
        app.exit(1 if failures else 0)

    for delay_ms, step in ((300, connect), (1500, laser_on), (9000, check), (10500, finish),
                           (12000, write_summary)):
        QTimer.singleShot(delay_ms, step)


if __name__ == "__main__":
    main()
