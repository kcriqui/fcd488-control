# Coherent Sapphire commands on the FCD488

The FCD488 was made as a functional replacement for Coherent Sapphire lasers, and besides its own commands it accepts part of the Sapphire's serial command set. These commands are in neither the FCD488 manual nor its `HELP` list. FCD488 Control doesn't use them.

Everything here was tried on one FCD488 (firmware `Ver 2.21`, December 2026), with the laser off and running at 18 and 22 mW. Other units or firmware may differ. The link is the same 19200 baud 8N1, with commands ended by a CR. `?X` reads and `X=n` sets. Lower case works too.

**`L=1` turns the laser on.** It is a Class 3B laser: take the same precautions as for `LON`.

## Set commands

| Command | Reply | What it does | FCD488's own command |
|---|---|---|---|
| `L=1` | empty line | laser on | `LON` |
| `L=0`, or `L` alone | empty line | laser off | `LOFF` |
| `P=n` (or `P n`) | empty line | power setpoint in mW, decimals kept; works with the laser off or running | `SM P n` |
| `SC=n` | `OK` | current setpoint in mA; doesn't change the mode (tried with the laser off only) | `SC n` |
| `E=1` / `E=0` | empty line | echo and the `FCD490>` prompt on / off | `SE ON` / `SE OFF` |
| `>=1` / `>=0` | empty line | the same as `E=1` / `E=0` | `SE ON` / `SE OFF` |

Most of these answer with an empty line instead of `OK`, so read the value back to be sure a command was taken. The FCD488's own commands answer `OK` and are the better choice in a program.

## Queries

| Query | Example reply | Meaning | FCD488's own command |
|---|---|---|---|
| `?L` | `0` / `1` | laser off / on | none as direct |
| `?P` | `22.0` | measured power, mW | `GP` |
| `?C` | `314.5 mA` or `0.314` (see below) | diode current | `GC` |
| `?SC` | `339.6 mA` or `0.340` (see below) | current setpoint | `GCS` |
| `?E` | `0` | echo off / on | `GE` |
| `?BT` | `20.34` | base-plate temperature, °C | `GBT` |
| `?DT` | `20.00` | diode temperature, °C | `GLT` |
| `?DST` | `20.00` | diode temperature setpoint, °C | `GLTS` |
| `?F` | `0` | fault number (0 = none) | `GA` |
| `?FF` | `0` | fault bits (0 = none) | `GA` |
| `?FL` | `System OK` | faults as text | `GA` |

## Watch out: the current readings can switch to amps

After `?P`, `?BT` or `P=n`, the laser gives currents in **amps, with no unit**: `GC`, `GCS`, `?C` and `?SC` answer `0.308` instead of `308 mA`. This doesn't time out. It ends at the next `GP`, `GPS`, `GLT`, `GLTS`, `GWT`, `?DT` or `?DST`.

If you type one of those three in this program's Console, the next current reading can therefore be 1000 times too small, for one point in the chart and the CSV log.

## Not accepted

These answer `ERROR: SYNTAX`: `?T`, `?K`, `?>`, `?H`, `?HH`, `?HID`, `?LT`, `?MAXLP`, `?MINLP`, `?MCR`, `?NOMP`, `?PI`, `?PID`, `?PSH`, `?PST`, `?SP`, `?STA`, `?SV`, `?SVPS`, `?WAVE`, `T=0`, `T=1`, `C=n` and `CLS`.

## Not tested

- `P=n` above 22 mW, and `P=n` or `SC=n` during warm-up (the laser refuses `SM` then).
- `?F`, `?FF` and `?FL` while a fault is present.
- `DST=n` (diode temperature setpoint), left alone on purpose: it is a calibration value.
