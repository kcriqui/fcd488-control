# FCD488 Control

GUI for the JDSU (now Lumentum) **FCD488 / FCD488FC** 488 nm frequency-doubled diode lasers, for
Windows and Linux. It was written in 2026 from the FCD488 User's Manual (JDSU 21097631 Rev 001, not
included) and the laser's own `HELP` list, because the original JDSU GUI is no longer available, and
it has been tested on two real FCD488s (firmware `Ver 2.21`).

> **Laser safety:** the FCD488 is a Class 3B laser product. Follow your laser safety procedures and
> wear suitable eye protection whenever it can emit. This software can switch the laser on.
>
> Not affiliated with or endorsed by JDSU or Lumentum. Provided as is, without warranty (see
> [LICENSE](LICENSE)).

## Running

```
pip install -r requirements.txt
python fcd488_control.py
```

To get a standalone `FCD488 Control.exe`, run `build_exe.bat`. The output goes in `dist\`.

For development, `python fcd488_control.py --simulator` adds a **Simulator (no hardware)** port and a
**Simulator** menu (interlock, base-plate alarm, restart warm-up). Users don't see either.
**Help → About** shows the version, support contact and credits.

## Logs

Every Connect starts a session in the `logs` folder next to the exe or script. If that folder
isn't writable, `Documents\FCD488 Control logs` is used instead. **Settings → Open log folder**
opens it. Each session writes:

- `YYYYMMDD_HHMMSS_<port>_console.log`: everything shown in the Console, plus a header with the
  version, port, line ending and stability criteria.
- `YYYYMMDD_HHMMSS_<port>_serial.log`: every command sent and the exact bytes received, with
  timing. Unsolicited bytes, such as the power-up banner, are logged too. About 2 MB per hour at 2 Hz.
- CSV chart data, if **Log to CSV** is on (it saves to the same folder by default).

`"FCD488 Control.exe" --selftest` runs the simulator for about 12 s and writes
`logs\selftest_result.txt` (PASS/FAIL). It's a quick check that the exe works on a new PC.
Built exes are attached to the GitHub Releases.

## Wiring (HD15 on the laser head)

| HD15 | Signal | DB9 (PC) |
|---|---|---|
| 4 | TxD (laser out) | 2 |
| 6 | RxD (laser in) | 3 |
| 10 | RS-232 ground | 5 |
| 1–3 | Interlock: jumper to enable | – |

Power: +5 V, 4 A, through the separate power connector. Serial default is 19200 8N1, no flow control.

## What it does

- **Connecting.** At startup the GUI connects to the last port used, if it's plugged in
  (Settings → *Connect at startup to the last port*, on by default). It first sends only `GV` and
  carries on only if the answer looks like an FCD488 (`Ver 2.21`); otherwise it stays disconnected,
  says so in the Console and doesn't retry. **Find laser** asks every USB-serial port `GV`, nothing
  else, and connects if exactly one FCD488 answers (with several, it lists them). Connecting never
  turns the laser on or changes a setpoint; it only sends `SE OFF` (echo off, the laser's default)
  and read commands. The port is opened exclusively on Linux/macOS, so a second program trying to use it gets
  "port in use" instead of mixing its commands with the GUI's. Opening a port can reset some
  other devices (e.g. an Arduino), which is why Find laser only runs when you press it.

- **Laser ON / OFF.** OFF is always available and is also bound to **Esc**. ON is disabled while
  `GET_ALARM` reports `INTERLOCK`.
- **Mode.** Power mode (constant power) is the default; current mode is selectable and asks for
  confirmation the first time. Power setpoints are capped at 22 mW, the laser's real limit, although
  `GET_PWR_LIM` reports 25 mW. Current mode allows up to 0.95 × `GET_CUR_LIM`. The setpoint box's
  tooltip shows the limit.
- **Live chart.** Diode current (left axis, mA) and output power (right axis, mW) on one time axis.
  The window can be 1 min, 10 min, 1 h or all data, and you can pause/resume, clear, and save a PNG.
- **No shutdown with the laser on.** While the laser is on, the computer won't log out, shut down
  or sleep: the shut-down dialog names FCD488 Control and the reason ("Laser is on: turn it off in
  FCD488 Control first"). On Linux this uses the desktop session and logind (needs the system's
  `python3-dbus`, standard on Mint/Ubuntu), so `reboot` in a terminal is refused too; on Windows it
  uses the standard shutdown-block reason (not yet tested on Windows). If the system terminates the
  app anyway, it turns the laser off on the way out. A crash or power cut can't be caught.
- **Logging.** CSV at the poll rate: time, current, power, mode, setpoint, temperatures (including the
  live waveguide setpoint), alarms, warnings, state and the raw `QUERY`, `GS` and `QSP` replies.
- **Show waveguide temperature** adds a plot under the chart: the waveguide temperature and its live
  setpoint. The live setpoint comes from `QSP` (query setpoints) field 2, converted with a bench fit
  (°C ≈ 0.009994 × count + 8.958); unlike `GWTS` it shows the laser's warm-up search, the small change it
  makes for each output power (≈ 0.02 °C per mW) and a 0.03 °C dither while stable. Diode and base-plate
  temperatures aren't plotted; they're watched and warned about instead.
- **Status** is read every 3 s: base plate, diode and waveguide temperatures (with setpoints; the
  waveguide's is the live one from `QSP`),
  both TEC currents, interlock (open/closed, taken from `GET_ALARM`), alarms, operating hours and firmware.
- **Laser panel:** the LASER ON and LASER OFF buttons, with the one that matches the laser highlighted,
  and a state; hover over it for details:
  - **OFF**: the laser is off.
  - **WARMUP**: from LASER ON until the laser itself reports warm-up done (`GET_STATUS` field 15 leaves 0,
    exactly when the top rear LED stops blinking red/green). This covers the TEC warm-up and the laser's stepped
    start-up (8 → 18 → 3 → 22 mW with emission off between steps).
  - **CURRENT**: running in current mode (fixed diode current). Power isn't regulated, so it isn't
    checked against limits.
  - **SETTLING**: warmed up in power mode, but the power is outside this tool's limits.
  - **STABLE**: the power has stayed within the limits for the hold time.
  - **FAULT**: the laser reports an alarm (`GET_ALARM`), e.g. the interlock is open.
  The CSV `state` column records the same state.
  - *Stable* means that, for the whole hold time (default 30 s), power stays within ±1 % of the
    setpoint, power noise is below 0.5 % RMS, and there are no alarms. Temperatures don't count:
    the laser retunes its waveguide setpoint while running, and stable output is what matters.
  - Once stable, the limits loosen ×2 so the indicator doesn't flicker. After an alarm clears,
    a fresh hold period is required.
  - Diode current is **not** checked by default, because it normally wanders while the power
    servo holds output. A current-trend check can be turned on.
  - "Stable after m:ss" (time to stable) and "Stable again" are logged in the Console; the chart has no markers.
    The state is also logged to the CSV.
  - The thresholds are placeholders and can be changed under **Settings → Stability criteria…**
    (saved between sessions). Tune them from a cold-start log.
- **Alarms** (reported by the laser via `GET_ALARM`) are shown in plain language in the Status
  section and in a red banner under the connection bar. Hover over the Alarms row for details.
  A base-plate temperature alarm shows a countdown to the manual's 2-minute automatic shutdown.
  Alarm texts the GUI doesn't recognise are still shown, marked "Undocumented".
- **Warnings** are worked out by this tool, not reported by the laser. They show in amber:
  - *Power not in spec*: in power mode with emission on, power is more than ±3 % (min ±0.3 mW)
    off the setpoint for 5 s.
  - *Base plate running hot*: the base plate is at 40 °C or more (the laser's own limit is about 45 °C).
  - *Diode / waveguide temperature off setpoint*: more than ±0.5 °C from the setpoint for 10 s, from
    60 s after LASER ON (the waveguide is compared with its live setpoint).
- **Console.** Sends any raw command, e.g. `HELP` or the other commands it lists.
  `PWD` (service login) is blocked. **Capture QUERY** sends `QUERY` and prints it decoded per
  Table 10, labelled unverified.

## Polling

The fast poll (selectable 0.5–5 Hz) sends `GC` and `GP`. The slow poll sends
`GBT GLT GWT GLTC GWTC GA`. On connect the GUI sends `SE OFF` (echo off) and reads
`GV GOH GCL GPL GPS GCS GLTS GWTS GM`.

## Confirmed on real hardware, and still open

Confirmed on two FCD488s (firmware `Ver 2.21`, December 2026):

- Commands end with a bare CR; replies end with CR LF. There is no `>` prompt, and numbers come with
  or without units (`0.0`, `0.0 mW`). Errors look like `ERROR: SYNTAX`.
- Echo is off by default (`SE ON` turns it on; the GUI sends `SE OFF`).
- `GET_STATUS` (`GS`) field 15 is a run code: 0 warming up, 5 ready in power mode, 2 current mode,
  1 stopped. It leaves 0 exactly when the top rear LED stops blinking.
- The power limit is 22 mW, although `GET_PWR_LIM` reports 25 mW (`SM P 25` gets `ERROR: VALUE_RANGE`).
- The laser retunes its waveguide setpoint while running, so `GWTS` read at connect goes stale;
  `QSP` field 2 gives the live value.
- Operating hours (`GOH`) count only laser-on time.
- No serial number can be read over RS-232.

Still open:

1. **Alarm texts.** Only `CUR` and `INTERLOCK` appear in the manual. The base-plate and -5 V alarm
   names are guesses, matched loosely (`BASE`/`PLATE`/`BP`/`BT` and `5V`/`NEG`/`VEE`). Add the real
   texts to `_ALARM_CATALOG` in `fcd488_protocol.py` once seen.
2. **`QUERY` (Table 10) scaling** for items 1, 5 and 6 isn't pinned down; `GS` and `QSP` cover most of it.
3. **`GET_CUR_LIM`** read 850 mA on both lasers; the manual says 950 mA. The GUI uses what the laser reports.
4. The shutdown guard is untested on Windows.

## Files

- `fcd488_control.py`: the GUI (PySide6 + pyqtgraph).
- `fcd488_protocol.py`: serial transport, reply parsing, the `FCD488` driver and the simulator.
  It has no GUI dependencies.
- `shutdown_guard.py`: blocks shutdown, log-out and sleep while the laser is on.
- `tools/qsp_experiment.py`, `tools/wsa_test.py`: bench experiments (they switch the laser on and off;
  close the GUI first, and only with the output into a power sensor).
- `test_fcd488_protocol.py`: unit tests (`python test_fcd488_protocol.py`).

## License

MIT, see [LICENSE](LICENSE). Copyright © 2026 Starlight Photonics. A built exe also contains
Qt for Python (PySide6, LGPL v3), pyqtgraph (MIT), pySerial (BSD) and NumPy (BSD).
