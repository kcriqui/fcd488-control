# PyInstaller recipe for the single-file Linux program. build_linux.sh runs it:
#
#     pyinstaller --noconfirm linux.spec
#
# makes dist/FCD488-Control (one executable file) and dist/licenses (the licence texts of
# everything in it; a copy is inside the file too).
#
# A single file is fine on Linux: the bootloader passes SIGTERM and SIGHUP on to the
# program, so LASER OFF is still sent when the system ends it, and the shutdown guard's
# locks are held by a helper process either way. (On Windows a single-file exe defeats
# the shutdown block: see build_exe.bat.)
#
# What PyInstaller would bundle is cut down first (collect_licenses.py says why): no
# GPL-only parts (libreadline, Qt Virtual Keyboard), no Qt parts the program doesn't use,
# no GTK, and of the build computer's system libraries only those still needed.

import os
import re
import sys

sys.path.insert(0, SPECPATH)
import collect_licenses

a = Analysis(
    ["fcd488_control.py"],
    pathex=[SPECPATH],
    excludes=["readline"],      # only the interactive prompt uses it; it links GPL libreadline
)

a.binaries, a.datas, removed, system_packages = collect_licenses.linux_select(
    list(a.binaries), list(a.datas), sys.prefix)
files = [source for place, source, kind in a.binaries if kind != "SYMLINK"]
glibc = collect_licenses.glibc_needed(files)
qt_libraries = sorted({found.group(1) for place, source, kind in a.binaries
                       for found in [re.search(r"libQt6(\w+)\.so", os.path.basename(place))] if found})

licenses = os.path.join(DISTPATH, "licenses")
collect_licenses.write_licenses(collect_licenses.Path(licenses), qt_libraries, system_packages, glibc)
for folder, _, names in os.walk(licenses):
    for name in names:
        path = os.path.join(folder, name)
        a.datas.append((os.path.join("licenses", os.path.relpath(path, licenses)), path, "DATA"))

print(f"linux.spec: took out {len(removed)} files; {len(files)} libraries stay, "
      f"{sum(len(v) for v in system_packages.values())} of them from {len(system_packages)} system packages")
print(f"linux.spec: needs glibc {glibc} or newer")

pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, a.binaries, a.datas, [],
    name="FCD488-Control",
    console=False,
    upx=False,
)
