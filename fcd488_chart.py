"""The live chart: diode current (left axis) and output power (right axis) against time,
plus an optional waveguide-temperature plot underneath on the same time axis.

Both plots have fixed or computed ranges and no mouse zoom, so the view never jumps
around while the laser is being watched.
"""

from __future__ import annotations

import math

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QVBoxLayout, QWidget

CURRENT_COLOR = "#e8710a"
POWER_COLOR = "#1a73e8"
WGP_COLOR = "#188038"       # waveguide temperature

# The power axis is never shorter than this. Bench: GP reports power in 0.1 mW steps
# (21.9 / 22.0 at 22 mW); on a tightly fitted axis those steps looked like dropouts.
POWER_MIN_SPAN_MW = 2.0


class LiveChart(QWidget):
    """add() a current/power sample, add_temps() a waveguide reading; the chart redraws
    itself unless paused. set_window() picks how much history is shown (None = all)."""

    def __init__(self, current_max_ma: float = 850.0):
        super().__init__()
        self.t: list[float] = []      # sample times (epoch seconds)
        self.cur: list[float] = []    # diode current, mA
        self.pwr: list[float] = []    # output power, mW
        self.window_s: float | None = 60
        self.paused = False
        self.cur_max = current_max_ma

        self.plot = pg.PlotWidget(axisItems={"bottom": pg.DateAxisItem()})
        main = self.plot.getPlotItem()
        main.showGrid(x=True, y=True, alpha=0.25)
        main.setLabel("left", "Diode current (mA)", color=CURRENT_COLOR)
        main.setLabel("right", "Output power (mW)", color=POWER_COLOR)
        main.setLabel("bottom", "Time")
        main.setMouseEnabled(x=False, y=False)   # fixed scales: no mouse zoom or pan
        main.setMenuEnabled(False)               # its "View All" would re-autoscale
        main.hideButtons()                       # the corner "A" autoscale button
        main.setClipToView(True)
        main.setDownsampling(auto=True, mode="peak")
        main.vb.setAutoVisible(y=True)

        # pyqtgraph has one y axis per view box, so power gets a second view box that
        # shares the x axis and is drawn on top of the first.
        self.power_view = pg.ViewBox()
        self.power_view.setMouseEnabled(x=False, y=False)
        self.power_view.setMenuEnabled(False)
        self.power_view.setAutoVisible(y=True)
        main.showAxis("right")
        main.scene().addItem(self.power_view)
        main.getAxis("right").linkToView(self.power_view)
        main.getAxis("right").setGrid(False)   # the grid follows the current axis only
        self.power_view.setXLink(main)
        self.power_view.setLimits(yMin=0)      # power never goes below 0 mW
        self.power_view.disableAutoRange(axis=pg.ViewBox.YAxis)   # set in _range_power
        main.vb.sigResized.connect(self._sync_views)

        legend = main.addLegend(offset=(10, 10))
        self.curve_cur = main.plot(pen=pg.mkPen(CURRENT_COLOR, width=2),
                                   name="Diode current (mA)")
        self.curve_pwr = pg.PlotDataItem(pen=pg.mkPen(POWER_COLOR, width=2))
        self.curve_pwr.setClipToView(True)
        self.curve_pwr.setDownsampling(auto=True, method="peak")
        self.power_view.addItem(self.curve_pwr)
        legend.addItem(self.curve_pwr, "Output power (mW)")

        self._build_temp_plot()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.plot, 3)
        layout.addWidget(self.temp_plot, 2)
        self.set_current_max(self.cur_max)

    def _build_temp_plot(self) -> None:
        """The optional plot under the chart: the waveguide temperature and its live setpoint
        (QSP field 2, which shows the laser's warm-up search, its per-power offset and its
        small steady-state dither; GWTS only shows the stored value). Diode and base-plate
        temperatures are watched and warned about instead of plotted."""
        self.tt: list[float] = []     # times of the temperature readings
        self.temps: dict[str, list[float]] = {"wgp": [], "wgp_sp": []}
        self.temp_plot = pg.PlotWidget(axisItems={"bottom": pg.DateAxisItem()})
        plot = self.temp_plot.getPlotItem()
        plot.showGrid(x=True, y=True, alpha=0.25)
        plot.setLabel("left", "Waveguide (°C)", color=WGP_COLOR)
        plot.setMouseEnabled(x=False, y=False)
        plot.setMenuEnabled(False)
        plot.hideButtons()
        plot.setXLink(self.plot.getPlotItem())
        plot.addLegend(offset=(10, 10))
        self.temp_curves = {
            "wgp": plot.plot(pen=pg.mkPen(WGP_COLOR, width=2), name="Waveguide",
                             connect="finite"),
            "wgp_sp": plot.plot(pen=pg.mkPen(WGP_COLOR, width=1, style=Qt.PenStyle.DashLine),
                                name="Waveguide setpoint (live)", connect="finite"),
        }
        self.temp_plot.hide()

    def set_temps_visible(self, on: bool) -> None:
        self.temp_plot.setVisible(on)

    def set_current_max(self, ma: float) -> None:
        """Fix the current axis at 0 to the current limit rounded up to the next 100 mA
        (850 -> 900). Bench: the current peaks at ~858 mA during the start-up search, just
        above the 850 mA limit, and this keeps that peak in view."""
        self.cur_max = ma
        top = (math.floor(ma / 100) + 1) * 100
        view = self.plot.getPlotItem().vb
        view.setLimits(yMin=0)
        view.disableAutoRange(axis=pg.ViewBox.YAxis)
        view.setYRange(0, top, padding=0)

    def _sync_views(self) -> None:
        """Keep the power view box exactly on top of the main one when it resizes."""
        main_view = self.plot.getPlotItem().vb
        self.power_view.setGeometry(main_view.sceneBoundingRect())
        self.power_view.linkedViewChanged(main_view, self.power_view.XAxis)

    # ---- data ----------------------------------------------------------------------------

    def add(self, t: float, cur: float, pwr: float) -> None:
        self.t.append(t)
        self.cur.append(cur)
        self.pwr.append(pwr)
        if not self.paused:
            self.redraw()

    def add_temps(self, t: float, values: dict) -> None:
        """values: 'wgp' and 'wgp_sp' in °C (None where not read; drawn as a gap)."""
        self.tt.append(t)
        for key, series in self.temps.items():
            value = values.get(key)
            series.append(np.nan if value is None else value)
        if not self.paused:
            self.redraw()

    def clear(self) -> None:
        for series in (self.t, self.cur, self.pwr, self.tt, *self.temps.values()):
            series.clear()
        self.set_current_max(self.cur_max)
        self.redraw()

    # ---- view ----------------------------------------------------------------------------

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
        main = self.plot.getPlotItem()
        now = self.t[-1]
        if self.window_s is None:
            main.setXRange(self.t[0], max(now, self.t[0] + 1), padding=0.01)
        else:
            main.setXRange(now - self.window_s, now, padding=0)
        self._range_power(t)

    def _range_power(self, t: np.ndarray) -> None:
        """Fit the power axis to the visible data, but never shorter than POWER_MIN_SPAN_MW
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
        self.power_view.setYRange(max(0.0, lo - pad), hi + pad, padding=0)
