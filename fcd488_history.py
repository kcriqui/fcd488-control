"""The chart's memory: a series of (time, value) readings that never grows past a fixed size.

Why: the chart used to keep every reading and hand all of them to the plot at every redraw,
so its memory and the work per redraw grew for as long as the program ran (at 5 Hz that is
432,000 readings a day).

A History holds at most MAX_POINTS points, in two parts:
  * the newest MAX_POINTS / 2 readings, exactly as read. At 5 Hz that is 5.5 hours, so the
    chart's 1 min, 10 min and 1 h windows never see anything else;
  * before those, an overview of everything older: of every `spacing` readings in a row only
    the lowest and the highest are kept. When the overview outgrows MAX_POINTS / 4 points it
    is halved (the spacing doubles). So it always has between about MAX_POINTS / 8 and
    MAX_POINTS / 4 points, spread evenly over the old part of the run however long that is.

What this costs the chart's "All" window: nothing that can be seen. A brief dropout or peak
keeps its full depth or height; only its time is known less exactly (to within `spacing`
readings), and with 25,000 or more overview points across the chart's width that is far less
than a pixel. The CSV log, not the chart, is the complete record.

No Qt or numpy imports: tested in test_fcd488_protocol.py.
"""

from __future__ import annotations

import math
from array import array

# Points kept per series. Memory: 16 bytes a point, so 3.2 MB per series, and the chart has
# four (current, power, waveguide temperature and its setpoint).
MAX_POINTS = 200_000


class History:
    """One series for the chart. append() a reading; `times` and `values` hold the points,
    oldest first (arrays of floats; a missing reading is NaN and is drawn as a gap)."""

    def __init__(self, max_points: int = MAX_POINTS):
        self.max_points = max_points
        self.clear()

    def clear(self) -> None:
        self.times = array("d")
        self.values = array("d")
        self.overview_len = 0    # how many of the points, from the start, are the overview
        self.spacing = 2         # each overview pair (lowest, highest) stands for this many
                                 # readings; 2 = nothing has been left out yet

    def __len__(self) -> int:
        return len(self.times)

    def append(self, t: float, value: float) -> None:
        if len(self.times) >= self.max_points:
            self._make_room()
        self.times.append(t)
        self.values.append(value)

    def _make_room(self) -> None:
        """Full: move everything but the newest max_points / 2 readings into the overview.
        Takes about 0.05 s at MAX_POINTS, once every 50,000 readings or more (at 5 Hz, every
        2.8 hours)."""
        done = self.overview_len                           # already in the overview
        cut = len(self.times) - self.max_points // 2       # from here on: kept as read
        times, values = self.times[:done], self.values[:done]
        # The readings between the overview and the cut join it, at the overview's spacing.
        joining = thin(self.times[done:cut], self.values[done:cut], self.spacing)
        times.extend(joining[0])
        values.extend(joining[1])
        if len(times) > self.max_points // 4:
            # Halve the overview: of every two pairs (4 points), keep the lowest and the
            # highest point.
            times, values = thin(times, values, 4)
            self.spacing *= 2
        self.overview_len = len(times)
        self.times = times + self.times[cut:]
        self.values = values + self.values[cut:]


def thin(times: array, values: array, group: int) -> tuple[array, array]:
    """Of every `group` points in a row, keep two: the one with the lowest value and the
    one with the highest, in the order they came. So a run of points shrinks to 2 / group
    of its length, and no dip or peak in it gets any smaller. Returns (times, values)."""
    kept_times, kept_values = array("d"), array("d")
    for first in range(0, len(values), group):
        last = min(first + group, len(values)) - 1         # the final group may be shorter
        for i in _lowest_and_highest(values, first, last):
            kept_times.append(times[i])
            kept_values.append(values[i])
    return kept_times, kept_values


def _lowest_and_highest(values: array, first: int, last: int) -> list[int]:
    """Where the lowest and the highest reading of values[first..last] are: two indexes, in
    order (all of them, if the stretch has only one or two points). Missing readings (NaN)
    are passed over."""
    if last - first < 2:
        return list(range(first, last + 1))
    readings = [i for i in range(first, last + 1) if not math.isnan(values[i])]
    if not readings:
        return [first, last]        # nothing was read in this stretch: it stays a gap
    lowest = min(readings, key=values.__getitem__)
    highest = max(readings, key=values.__getitem__)
    if lowest == highest:
        # One point is both: a flat stretch (all readings equal), or a single reading among
        # missing ones. Keep the stretch's first point with it (its last, if the point is
        # the first), so a flat stretch keeps its two ends and a gap beside a lone reading
        # stays a gap.
        highest = last if lowest == first else first
    return sorted((lowest, highest))
