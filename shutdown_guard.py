"""Keep the computer from shutting down, logging out or sleeping while the laser is on.

On 2026-12-14 the lab laptop rebooted with the laser running: the desktop killed the GUI
during log-out, so its "turn the laser off?" prompt never ran. While the guard is active:

* Linux: a small helper, run with the system's Python and its python3-dbus (no extra
  package in the app), takes two locks and holds them until the GUI releases it, closes
  or dies (its stdin closes):
    - a session-manager inhibit (org.gnome.SessionManager, also provided by Cinnamon):
      the log-out / shut-down dialog stops and names this app and the reason;
    - a logind "block" inhibitor for shutdown and sleep: `reboot` / `shutdown` from a
      terminal are refused too.
* Windows: ShutdownBlockReasonCreate gives the window a reason, and the GUI cancels the
  end-session request (Qt's commitDataRequest), so Windows shows "Closing 1 app and
  restarting", this app and the reason, with Cancel and "Restart anyway".
  SetThreadExecutionState holds off the sleep Windows starts by itself when the computer
  is idle. A sleep the user asks for (Start menu, power button, closing the lid) can't
  be refused by a program on Windows: SuspendWatch tells the GUI when Windows announces
  it, and the GUI turns the laser off in the 2 s Windows allows.
  Tested in a Windows 11 virtual machine (2026-12-15). The block only works when the
  program is a single process: Windows closes a windowless parent process at once and
  its child goes with it, so a PyInstaller --onefile exe (bootloader + program) or a
  start through a venv's python launcher is restarted without any warning. That is why
  build_exe.bat makes a folder (--onedir).
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading

from PySide6.QtCore import QAbstractNativeEventFilter, QObject, Signal

REASON = "Laser is on: turn it off in FCD488 Control first"

# SetThreadExecutionState flags: keep the system awake, until told otherwise.
_ES_CONTINUOUS, _ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001

_LINUX_HELPER = r'''
import sys
who, why = sys.argv[1], sys.argv[2]
held = []
try:
    import dbus
except ImportError:
    print("cannot block shutdown: the system Python has no dbus module (python3-dbus)", flush=True)
    sys.exit(1)
try:
    sm = dbus.SessionBus().get_object("org.gnome.SessionManager", "/org/gnome/SessionManager")
    held.append(sm.Inhibit(who, dbus.UInt32(0), why, dbus.UInt32(1 | 4),   # log-out, suspend
                           dbus_interface="org.gnome.SessionManager"))
    print("log-out and suspend blocked by the desktop session", flush=True)
except Exception as e:
    print(f"session inhibit failed: {e}", flush=True)
try:
    lg = dbus.SystemBus().get_object("org.freedesktop.login1", "/org/freedesktop/login1")
    held.append(lg.Inhibit("shutdown:sleep", who, why, "block",
                           dbus_interface="org.freedesktop.login1.Manager"))
    print("shutdown and sleep blocked by the system (logind)", flush=True)
except Exception as e:
    print(f"logind inhibit failed: {e}", flush=True)
sys.stdin.read()   # hold the locks until the GUI closes the pipe or exits
'''


class ShutdownGuard(QObject):
    """set_active(True) while the laser is on; set_active(False) once it is off."""

    note = Signal(str)   # status text for the console (emitted from a helper thread)

    def __init__(self, window, app_name: str):
        super().__init__(window)
        self.window = window
        self.app_name = app_name
        self.active = False
        self._proc: subprocess.Popen | None = None

    def set_active(self, on: bool) -> None:
        if on == self.active:
            return
        self.active = on
        try:
            if sys.platform.startswith("linux"):
                self._linux_start() if on else self._linux_stop()
            elif sys.platform == "win32":
                self._windows(on)
        except Exception as e:     # never let the guard break laser control
            self.note.emit(f"shutdown guard: {e}")

    # -- Linux ---------------------------------------------------------------
    def _linux_start(self) -> None:
        python = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else "python3"
        # A packaged build (PyInstaller) runs with LD_LIBRARY_PATH pointing at its own
        # copies of system libraries. The helper is the system's Python and must load the
        # system's libraries, so it gets the path as it was before.
        env = dict(os.environ)
        if getattr(sys, "frozen", False):
            before = env.pop("LD_LIBRARY_PATH_ORIG", None)
            if before is None:
                env.pop("LD_LIBRARY_PATH", None)
            else:
                env["LD_LIBRARY_PATH"] = before
        self._proc = subprocess.Popen(
            [python, "-I", "-c", _LINUX_HELPER, self.app_name, REASON],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, env=env)
        proc = self._proc

        def relay() -> None:
            for line in proc.stdout:
                self.note.emit(f"Laser on: {line.strip()}")

        threading.Thread(target=relay, daemon=True).start()

    def _linux_stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            proc.stdin.close()          # the helper exits and its locks go with it
            proc.wait(timeout=2)
        except Exception:
            proc.kill()
        self.note.emit("Shutdown and log-out no longer blocked")

    # -- Windows -------------------------------------------------------------
    def _windows(self, on: bool) -> None:
        # Both calls belong to the thread that makes them (the GUI thread, which owns the
        # window): set_active is only ever called from there.
        import ctypes
        from ctypes import wintypes
        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
        hwnd = wintypes.HWND(int(self.window.winId()))
        kernel32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
        kernel32.SetThreadExecutionState.restype = wintypes.DWORD
        if on:
            user32.ShutdownBlockReasonCreate.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
            user32.ShutdownBlockReasonCreate.restype = wintypes.BOOL
            blocked = user32.ShutdownBlockReasonCreate(hwnd, REASON)
            awake = kernel32.SetThreadExecutionState(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED)
            self.note.emit("Laser on: " + "; ".join((
                "shutdown, restart and sign-out blocked" if blocked
                else "could NOT block shutdown, restart and sign-out",
                "automatic sleep held off" if awake else "could NOT hold off automatic sleep")))
        else:
            user32.ShutdownBlockReasonDestroy.argtypes = [wintypes.HWND]
            user32.ShutdownBlockReasonDestroy(hwnd)
            kernel32.SetThreadExecutionState(_ES_CONTINUOUS)
            self.note.emit("Shutdown and sign-out no longer blocked")


class SuspendWatch(QAbstractNativeEventFilter):
    """Windows only: calls on_suspend() when Windows announces that the computer is going
    to sleep or hibernate, and on_resume() when it is awake again. Install it with
    QApplication.installNativeEventFilter and keep a reference to it.

    Windows sends WM_POWERBROADCAST to every top-level window, also Qt's hidden ones, so
    each notice arrives several times: only the first one of each kind is passed on."""

    _WM_POWERBROADCAST = 0x0218
    _PBT_APMSUSPEND = 0x0004
    _PBT_APMRESUMEAUTOMATIC = 0x0012

    def __init__(self, on_suspend, on_resume):
        super().__init__()
        self.on_suspend, self.on_resume = on_suspend, on_resume
        self.suspended = False

    def nativeEventFilter(self, event_type, message):
        try:
            from ctypes import wintypes
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == self._WM_POWERBROADCAST:
                if msg.wParam == self._PBT_APMSUSPEND and not self.suspended:
                    self.suspended = True
                    self.on_suspend()
                elif msg.wParam == self._PBT_APMRESUMEAUTOMATIC and self.suspended:
                    self.suspended = False
                    self.on_resume()
        except Exception:      # never let this break the program's message handling
            pass
        return False, 0
