# FCD488 Control

GUI for the JDSU (now Lumentum) **FCD488 / FCD488FC** 488 nm frequency-doubled diode lasers, for Windows and Linux. It replaces the original JDSU GUI, which is no longer available, and has been tested on two real FCD488s (firmware `Ver 2.21`).

![The FCD488 Control window: laser on and stable, with the chart of diode current and output power](docs/images/screenshot.png)

*The program running on its built-in simulator (no laser connected), on Linux.*

For the laser's commands, wiring and specifications, see the **FCD488 User's Manual** (JDSU 21097631), available from Lumentum; it isn't included here.

> **Laser safety:** the FCD488 is a Class 3B laser product. Follow your laser safety procedures and wear suitable eye protection whenever it can emit. This software can switch the laser on.
>
> Not affiliated with or endorsed by JDSU or Lumentum. Provided as is, without warranty (see [LICENSE](LICENSE)).

## Running

On Linux, run `./run.sh` (options are passed on, e.g. `./run.sh --simulator`). The first run sets up a private Python environment in `.venv` and installs the packages; later runs start straight away. It needs `python3-venv`, and on Mint/Ubuntu `libxcb-cursor0` for Qt. To use the serial port without `sudo`, add yourself to the `dialout` group and log in again.

Anywhere else:

```
pip install -r requirements.txt
python fcd488_control.py
```

On Windows no Python is needed: download the zip from the [latest release](https://github.com/kcriqui/fcd488-control/releases/latest), unzip it anywhere and start `FCD488 Control.exe`; the `_internal` folder must stay next to it. To build that zip yourself, run `build_exe.bat`: it makes the folder `dist\FCD488 Control` and `dist\FCD488-Control-windows.zip`. It is a folder and not a single-file exe on purpose: a single-file exe runs as two processes, and Windows then restarts or shuts down without warning while the laser is on.

On Linux there is a single-file program that needs no Python either: download the `linux-x86_64.tar.gz` from the [latest release](https://github.com/kcriqui/fcd488-control/releases/latest), unpack it and start `./FCD488-Control`. It carries its own Qt and X11 libraries, so `libxcb-cursor0` isn't needed; serial-port access (the `dialout` group) still is. It needs glibc 2.38 or newer (Ubuntu 24.04, Mint 22, Debian 13 and newer); on older systems use `./run.sh`. On Linux one file is fine: the shutdown guard and LASER OFF on a forced close work the same as from source. To build it yourself, run `./build_linux.sh` on Debian, Ubuntu or Mint: it makes `dist/FCD488-Control`, the `licenses` folder for it and a `.tar.gz` of both, and the result runs on systems at least as new as the one it was built on.

For development, `python fcd488_control.py --simulator` adds a **Simulator (no hardware)** port and a **Simulator** menu (interlock, base-plate alarm, restart warm-up). Users don't see either. **Help → About** shows the version, support contact and credits.

## Logs

Logs go in the `logs` folder next to the exe or script. If that folder isn't writable, `Documents\FCD488 Control logs` is used instead. **Settings → Open log folder** opens it. Each Connect can write:

- `YYYYMMDD_HHMMSS_<port>_console.log`: everything shown in the Console (commands, replies, state changes, alarms and warnings, with times), plus a header with the version, port and stability criteria. **On by default** (Settings → *Keep a console log*): it's small, and after a long unattended run it shows whether an anomaly came from the laser (an alarm, a warm-up restart, lost contact) or from something else.
- `YYYYMMDD_HHMMSS_<port>_serial.log`: every command sent and the exact bytes received, with timing. About 2 MB per hour at 2 Hz. **Off by default** (Settings → *Keep a serial trace*); it's for debugging this program.
- CSV chart data, if **Log to CSV** is on (it saves to the same folder by default). The file is UTF-8. If it can't be opened or written, logging stops and a message says so.

Switching a log on or off takes effect at once, also while connected.

`"FCD488 Control.exe" --selftest` runs the simulator for about 12 s and writes `logs\selftest_result.txt` (PASS/FAIL, with each check; the exit code is 0 or 1). It passes if the simulated laser came on, gave output and was switched off again, and the run's two log files were written. It's a quick check that the exe works on a new PC.

## Wiring (HD15 on the laser head)

| HD15 | Signal | DB9 (PC) |
|---|---|---|
| 4 | TxD (laser out) | 2 |
| 6 | RxD (laser in) | 3 |
| 10 | RS-232 ground | 5 |
| 1–3 | Interlock: jumper to enable | – |

Serial default is 19200 8N1, no flow control.

### Power: +5 V, 4 A (4.5 to 5.5 V)

![Back of the laser: the HD15 connector on the left, the 6-pin power plug on the right, with the red +5 V wire at the bottom left of the plug and the black ground wire directly above it](docs/images/power-connector.jpg)

Power goes through the 6-pin connector (2 columns of 3) next to the HD15. Looking at the back of the laser, base plate down, with the plug's latch on the right:

| | Left column (HD15 side) | Right column (latch side) |
|---|---|---|
| Top | pin 3: not connected | not connected |
| Middle | **pin 2: ground** (black) | not connected |
| Bottom | **pin 1: +5 V** (red) | not connected |

![The unplugged power plug, seen from the side opposite the latch: the molded number 1 is above the red +5 V wire, the black ground wire is next to it in position 2, and position 3 is empty](docs/images/power-plug-pins.jpg)

The pin numbers are the ones molded into the plug, on the side opposite the latch. **The manual's Table 2 has them the other way round** (pin 1 ground, pin 2 +5 V). The wiring shown here runs the laser, and a voltmeter confirms +5 V on pin 1 and ground on pin 2. "Not connected" describes this cable. Check your own cable with a meter before plugging it in: reversed power may damage the laser.

## What it does

- **Connecting.** At startup the GUI connects to the last port used, if it's plugged in (Settings → *Connect at startup to the last port*, on by default). It first sends only `GV` and carries on only if the answer looks like an FCD488 (`Ver 2.21`); otherwise it stays disconnected, says so in the Console and doesn't retry. **Find laser** asks every USB-serial port `GV`, nothing else, and connects if exactly one FCD488 answers (with several, it lists them). Connecting never turns the laser on or changes a setpoint; it only sends `SE OFF` (echo off, the laser's default) and read commands. The port is opened exclusively on Linux/macOS, so a second program trying to use it gets "port in use" instead of mixing its commands with the GUI's. Opening a port can reset some other devices (e.g. an Arduino), which is why Find laser only runs when you press it.
- **Laser ON / OFF.** OFF is always available and is also bound to **Esc**, anywhere in the program, including while one of its dialogs is open (the one exception is a file dialog drawn by the operating system). ON is disabled while `GET_ALARM` reports `INTERLOCK`. **Opening the interlock only pauses the laser: it starts emitting again by itself, within seconds, when the interlock closes.** The GUI therefore still counts it as on (no shutdown, and it asks before closing). Press LASER OFF before closing the interlock and it stays off. Whether the laser is on is read back from the laser with each status read, so the display stays right if it was already running when you connected, was switched from the Console, or shut itself down; the Console notes it when the laser's report differs from the last button pressed. LASER OFF is sent up to three times until the laser acknowledges it. If it never does, or contact is lost while the laser is on, a warning says the laser may still be on, and a window that was closing stays open.
- **Mode.** Power mode (constant power) is the default; current mode is selectable and asks for confirmation, unless the laser is already running in current mode (then Apply only changes the current). Power setpoints are capped at 22 mW, the laser's real limit, although `GET_PWR_LIM` reports 25 mW. Current mode allows up to 0.95 × `GET_CUR_LIM`. The setpoint box's tooltip shows the limit.
- **Live chart.** Diode current (left axis, mA) and output power (right axis, mW) on one time axis. The window can be 1 min, 10 min, 1 h or all data, and you can pause/resume, clear, and save a PNG. The chart keeps the latest 100,000 readings of each curve exactly as read (5.5 h at 5 Hz, 14 h at 2 Hz). In a longer run, **All** still goes back to the start: the older part is kept as the lowest and highest of each stretch of readings (25,000 points or more, many more than the chart has pixels), so a brief dropout or peak stays visible at its full size. The CSV log is the complete record.
- **No shutdown with the laser on.** While the laser is on, the computer won't log out, shut down or sleep: the shut-down dialog names FCD488 Control and the reason ("Laser is on: turn it off in FCD488 Control first"). On Linux this uses the desktop session and logind (needs the system's `python3-dbus`, standard on Mint/Ubuntu), so `reboot` in a terminal is refused too; on Windows it uses the standard shutdown-block reason, so Windows shows "Closing 1 app and restarting" with FCD488 Control and that reason, and **Cancel** returns to the program. If the system ends the app anyway (on Windows: **Restart anyway**, or a forced shutdown), it turns the laser off on the way out. On Windows only the sleep that starts by itself when the computer is idle is held off. A sleep you ask for (Start menu, power button, closing a laptop's lid) can't be refused by a program, so there the program turns the laser off as the computer goes to sleep; it stays connected and shows the laser as off when the computer wakes. A crash or power cut can't be caught.
- **Logging.** CSV at the poll rate: time, current, power, mode, setpoint, temperatures, alarms, warnings, state and the laser's raw status replies.
- **Show waveguide temperature** adds a plot under the chart: the waveguide temperature and the setpoint the laser is currently using (it retunes the waveguide during warm-up and while running). Its scale fits the part in view. Diode and base-plate temperatures aren't plotted; they're watched and warned about instead.
- **Status** is read every 3 s: base plate, diode and waveguide temperatures with their setpoints, both TEC currents, interlock (open/closed, taken from `GET_ALARM`), alarms, operating hours and firmware.
- **Laser panel:** the LASER ON and LASER OFF buttons, with the one that matches the laser highlighted, and a state; hover over it for details:
  - **OFF**: the laser is off.
  - **WARMUP**: from LASER ON until the laser itself reports warm-up done, which is when the top rear LED stops blinking red/green. During warm-up the output steps through several levels and briefly drops to zero; that's normal. The laser refuses setpoint and mode changes until it's done; LASER OFF works.
  - **CURRENT**: running in current mode (fixed diode current). Power isn't regulated, so it isn't checked against limits.
  - **SETTLING**: warmed up in power mode, but the power is outside this tool's limits.
  - **STABLE**: the power has stayed within the limits for the hold time.
  - **FAULT**: the laser reports an alarm (`GET_ALARM`), e.g. the interlock is open.
  - *Stable* means that, for the whole hold time (default 30 s), power stays within ±1 % of the setpoint, power noise is below 0.5 % RMS, and there are no alarms. Temperatures don't count: the laser retunes its waveguide setpoint while running, and stable output is what matters.
  - Once stable, the limits loosen ×2 so the indicator doesn't flicker. After an alarm clears, a fresh hold period is required.
  - Diode current is **not** checked by default, because it normally wanders while the power servo holds output. A current-trend check can be turned on.
  - "Stable after m:ss" (time to stable) and "Stable again" are logged in the Console; the chart has no markers. The state is also logged in the CSV `state` column.
  - The thresholds are placeholders and can be changed under **Settings → Stability criteria…** (saved between sessions). Tune them from a cold-start log.
- **Alarms** (reported by the laser via `GET_ALARM`) are shown in plain language in the Status section and in a red banner under the connection bar. Hover over the Alarms row for details. A base-plate temperature alarm shows a countdown to the manual's 2-minute automatic shutdown. Alarm texts the GUI doesn't recognise are still shown, marked "Undocumented".
- **Warnings** are worked out by this tool, not reported by the laser. They show in amber:
  - *Power not in spec*: in power mode with emission on, power is more than ±3 % (min ±0.3 mW) off the setpoint for 5 s.
  - *Base plate running hot*: the base plate is at 40 °C or more (the laser's own limit is about 45 °C).
  - *Diode / waveguide temperature off setpoint*: more than ±0.5 °C from the setpoint for 10 s, from 60 s after LASER ON.
- **Console.** Sends any raw command from the manual, e.g. `HELP`. Blocked: `PWD` (super user login for restricted commands), `SB` / `SET_BAUD` (changing the baud rate cuts the link), `SLC` (sets the diode current in raw units and changes to current mode) and the undocumented settings `SCM` / `SET_COMP_MODE`, `CSP`, `SLP` and `PSP` from the laser's `HELP` list. None of these has been tried on a real laser, and most are a typing slip away from `SP`, `SC` and `SM`. **Capture QUERY** sends `QUERY` and prints it decoded per the manual's Table 10, labelled unverified.

## Polling

The GUI reads current and power at the selected rate (0.5–5 Hz) and the temperatures, TEC currents, alarms and mode every 3 s. It never changes a setting unless you do.

## Tested, and still open

Tested on two FCD488s (firmware `Ver 2.21`, December 2026): connecting, ON/OFF, power and current mode, warm-up detection, on/off read-back, alarms (interlock), the chart and logging.

- The highest power setpoint the laser accepts is 22 mW, although it reports a 25 mW limit, so the GUI caps power at 22 mW.
- No serial number can be read over RS-232.

Still open:

1. **Alarm texts.** Only `CUR` and `INTERLOCK` appear in the manual. The base-plate and -5 V alarm names are guesses, matched loosely. Add the real texts to `_ALARM_CATALOG` in `fcd488_monitoring.py` once seen.
2. **`QUERY`** decoding follows Table 10 and is partly unverified.
3. The current limit read 850 mA on both lasers; the manual says 950 mA. The GUI uses what the laser reports.
4. **Windows** was tested in a Windows 11 virtual machine against a simulated laser on a serial port (December 2026), not yet with a real laser: the build, the self-test, connecting, ON/OFF, the port lock, CSV logging, and the shutdown guard (restart blocked, LASER OFF on *Restart anyway* and on a forced restart, sleep held off). LASER OFF on going to sleep was tested with Windows' sleep notice sent to the program by a script, because that machine can't sleep. Signing out and Find laser weren't tried there.
5. **The single-file Linux build** was tested on Linux Mint 22.3 (X11) with the built-in simulator only: the self-test, the shutdown and log-out blocks, and LASER OFF on SIGTERM and SIGHUP. Not tried: a real laser, a Wayland desktop, another distribution. Its file dialogs are Qt's own, not the desktop's.

## Files

- `fcd488_control.py`: the main window and the worker thread that owns the serial port (PySide6).
- `fcd488_chart.py`: the live chart (pyqtgraph).
- `fcd488_history.py`: the chart's memory, which stays a fixed size however long the run. No GUI dependencies.
- `fcd488_protocol.py`: the serial link, reply parsing, the laser's status replies and the `FCD488` driver. No GUI dependencies.
- `fcd488_monitoring.py`: alarm descriptions, the warnings this tool works out, and the Stable check. No GUI dependencies.
- `fcd488_simulator.py`: a simulated laser for development and tests (`--simulator`, `--selftest`).
- `run.sh`: starts the program on Linux, setting up `.venv` on the first run.
- `build_exe.bat`: builds the Windows folder and zip. `build_linux.sh` builds the single-file Linux program, from the recipe `linux.spec`.
- `collect_licenses.py`: used by both builds. It takes out what PyInstaller bundles but the program doesn't use (some of it GPL-only) and makes the `licenses` folder, using the texts in `third-party-licenses/` for the packages that ship none.
- `docs/sapphire-commands.md`: the Coherent Sapphire serial commands the FCD488 also accepts.
- `shutdown_guard.py`: blocks shutdown, log-out and sleep while the laser is on.
- `tools/`: bench experiment scripts used during development (they switch the laser on and off; close the GUI first, and run them only with the output into a power sensor).
- `test_fcd488_protocol.py`: unit tests for the modules without a GUI (`python test_fcd488_protocol.py`).

## License

MIT, see [LICENSE](LICENSE). Copyright © 2026 Starlight Photonics. The Windows and Linux builds also contain Python (PSF License), Qt and Qt for Python (PySide6, LGPL v3), pyqtgraph (MIT), pySerial (BSD), NumPy (BSD) and colorama (BSD), and the Linux build a number of system libraries from the distribution it was built on; the licence texts and a list are in each build's `licenses` folder.
