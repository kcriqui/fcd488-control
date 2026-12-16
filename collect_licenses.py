"""What goes into a packaged build besides the program, and the licence texts for it.

PyInstaller bundles far more than the program uses, and some of it may not be passed on
under the program's terms:

* every Qt plugin that Qt GUI could load, and with them the Qt Virtual Keyboard, which Qt
  offers under the GPL only (not the LGPL), plus Qt PDF, Qt QML and Qt Quick;
* on Linux also the system's libreadline (GPL), the whole GTK 3 stack (through Qt's GTK
  theme plugin) and Qt's plugins for devices without a desktop.

The program uses none of these. They are taken out, and the build stops if a Qt library is
left that isn't on the list of used ones, so a newer PySide6 can't add one unnoticed.

Then the licence texts of everything that is left go into a folder "licenses": each
package's own files where its wheel has them, otherwise the copy kept in
third-party-licenses/ (a package with neither stops the build); on Linux also the
distribution's copyright file for every system library that is bundled.

* Windows: build_exe.bat runs  python collect_licenses.py "dist\\FCD488 Control"  on the
  folder PyInstaller made.
* Linux: linux.spec (run by build_linux.sh) calls linux_select() and write_licenses()
  while PyInstaller builds the single file.

Standard library only.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from importlib import metadata
from pathlib import Path

HERE = Path(__file__).resolve().parent
KEPT_TEXTS = HERE / "third-party-licenses"

# Qt libraries the program (or pyqtgraph) uses; all are offered under the LGPL v3.
QT_USED = {"Core", "Gui", "Widgets", "Svg", "OpenGL", "OpenGLWidgets", "Network", "Test"}
# What the Linux desktop plugins (X11, Wayland, D-Bus) need on top; LGPL v3 as well.
QT_USED_LINUX = QT_USED | {"DBus", "XcbQpa", "WaylandClient", "WlShellIntegration"}

# Windows: bundled by PyInstaller but not used; paths under _internal/PySide6.
QT_UNUSED = ("Qt6VirtualKeyboard*.dll", "plugins/platforminputcontexts/qtvirtualkeyboardplugin.dll",
             "Qt6Pdf*.dll", "plugins/imageformats/qpdf.dll",
             "Qt6Quick*.dll", "Qt6Qml*.dll")
QT_NEVER = ("virtualkeyboard", "qt6pdf", "qpdf", "qt6quick", "qt6qml")   # must not be left, in any file name

# Linux: the same, as one pattern on the file's place in the bundle, plus the plugins for
# devices without a desktop (eglfs, linuxfb, VNC...) and Qt's GTK 3 theme, which would copy
# the build computer's GTK into the program.
LINUX_UNUSED = re.compile(
    r"qt6(virtualkeyboard|pdf|quick|qml|eglfs)|qtvirtualkeyboardplugin|imageformats/libqpdf\."
    r"|platforms/libq(eglfs|linuxfb|minimalegl|vkkhrdisplay|vnc)\.|egldeviceintegrations/"
    r"|generic/libqevdev|platformthemes/libqgtk3\.", re.IGNORECASE)
# Must not be in a Linux build under any name: GPL without a linking exception.
LINUX_NEVER = ("readline", "gdbm", "virtualkeyboard")

LICENCE_FILE = re.compile(r"licen[cs]e|copying|notice", re.IGNORECASE)


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def is_qt(name: str) -> bool:
    return norm(name).startswith(("pyside6", "shiboken6"))


def bundled_packages() -> list[metadata.Distribution]:
    """The packages in requirements.txt and everything they need, as installed here."""
    wanted = [re.split(r"[<>=!~;\[ ]", line.strip(), maxsplit=1)[0]
              for line in (HERE / "requirements.txt").read_text().splitlines()
              if line.strip() and not line.startswith("#")]
    found: dict[str, metadata.Distribution] = {}
    while wanted:
        name = wanted.pop()
        if norm(name) in found:
            continue
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            continue                          # a requirement for another platform
        found[norm(name)] = dist
        for requirement in dist.requires or []:
            if "extra ==" not in requirement:
                wanted.append(re.split(r"[<>=!~;\[ (]", requirement.strip(), maxsplit=1)[0])
    return [found[key] for key in sorted(found)]


def package_licence_files(dist: metadata.Distribution) -> list[Path]:
    files = []
    for entry in dist.files or []:
        parts = Path(str(entry)).parts
        if parts and parts[0].endswith(".dist-info") and (
                "licenses" in parts[1:-1] or LICENCE_FILE.search(parts[-1])):
            path = Path(dist.locate_file(entry))
            if path.is_file():
                files.append(path)
    return files


def app_version() -> str:
    found = re.search(r'^APP_VERSION = "([^"]+)"', (HERE / "fcd488_control.py").read_text(encoding="utf-8"), re.M)
    return found.group(1) if found else "?"


# ------------------------------------------------------------------------------------------
# Windows: the folder PyInstaller made
# ------------------------------------------------------------------------------------------

def remove_unused_qt(folder: Path) -> list[str]:
    qt = folder / "_internal" / "PySide6"
    removed = []
    for pattern in QT_UNUSED:
        for path in sorted(qt.glob(pattern)):
            path.unlink()
            removed.append(path.relative_to(qt).as_posix())
    left = [p for p in folder.rglob("*") if p.is_file() and any(word in p.name.lower() for word in QT_NEVER)]
    extra = sorted(p.name for p in qt.glob("Qt6*.dll") if p.stem[3:] not in QT_USED)
    if left or extra:
        sys.exit("collect_licenses: Qt parts in the build that are not on the list of used ones: "
                 + ", ".join([p.relative_to(folder).as_posix() for p in left] + extra)
                 + "\nCheck their licence, then add them to QT_USED or QT_UNUSED in collect_licenses.py.")
    return removed


# ------------------------------------------------------------------------------------------
# Linux: PyInstaller's list of files, before it packs them
# ------------------------------------------------------------------------------------------

def _needed_by(files: list[str]) -> set[str]:
    """Every shared library the given files load, directly or through another library."""
    needed = set()
    for file in files:
        listing = subprocess.run(["ldd", file], capture_output=True, text=True).stdout
        for line in listing.splitlines():
            found = re.search(r"=> (/\S+)", line)
            if found:
                needed.add(os.path.realpath(found.group(1)))
    return needed


def linux_select(binaries: list[tuple], datas: list[tuple],
                 build_env: str) -> tuple[list[tuple], list[tuple], list[str], dict[str, list[str]]]:
    """Go through PyInstaller's lists of (place in the bundle, file, kind): the binaries,
    and the data files, which include the links to libraries.

    Returns the binaries and the data files to keep, the names taken out, and the system
    libraries that stay, by the Debian/Ubuntu package they come from. Taken out: the
    unused parts (LINUX_UNUSED), then every system library that only those needed, then
    the links to anything taken out. Stops the build if something on LINUX_NEVER, or a Qt
    library that isn't on the list, is left."""
    build_env = os.path.realpath(build_env) + os.sep

    def from_system(entry) -> bool:
        return entry[2] != "SYMLINK" and not os.path.realpath(entry[1]).startswith(build_env)

    def loose_library(entry) -> bool:      # a library copied in only because something links to it
        return (entry[2] == "BINARY" and from_system(entry) and "/" not in entry[0]
                and not entry[0].startswith("libpython"))

    wanted = [e for e in binaries if not LINUX_UNUSED.search(e[0])]
    needed = _needed_by([e[1] for e in wanted if e[2] != "SYMLINK" and not loose_library(e)])
    kept = [e for e in wanted if e[2] == "SYMLINK" or not loose_library(e)
            or os.path.realpath(e[1]) in needed]
    kept_datas = [e for e in datas if not LINUX_UNUSED.search(e[0])]
    places = {e[0] for e in kept + kept_datas if e[2] != "SYMLINK"}

    def not_dangling(entry) -> bool:       # a link, to a file that is still there
        return entry[2] != "SYMLINK" or entry[1] in places

    kept = [e for e in kept if not_dangling(e)]
    kept_datas = [e for e in kept_datas if not_dangling(e)]
    removed = sorted({e[0] for e in binaries + datas} - {e[0] for e in kept + kept_datas})

    names = [e[0] for e in kept + kept_datas]
    never = [n for n in names if any(word in n.lower() for word in LINUX_NEVER)]
    extra = sorted({n for n in names
                    for found in [re.search(r"libQt6(\w+)\.so", os.path.basename(n))]
                    if found and found.group(1) not in QT_USED_LINUX})
    if never or extra:
        sys.exit("collect_licenses: parts in the build that are not on the list of used ones: "
                 + ", ".join(never + extra)
                 + "\nCheck their licence, then add them to QT_USED_LINUX or LINUX_UNUSED in collect_licenses.py.")

    packages: dict[str, list[str]] = {}
    for entry in kept:
        if not from_system(entry):
            continue
        for path in dict.fromkeys((entry[1], os.path.realpath(entry[1]),
                                   re.sub(r"^/lib/", "/usr/lib/", entry[1]))):
            owner = subprocess.run(["dpkg", "-S", path], capture_output=True, text=True).stdout
            owner = [line for line in owner.splitlines() if not line.startswith("diversion")]
            if owner:
                packages.setdefault(owner[0].split(":")[0], []).append(os.path.basename(entry[0]))
                break
        else:
            sys.exit(f"collect_licenses: {entry[1]} belongs to no installed package (dpkg -S), so there is "
                     "no licence text for it. This build is made for Debian, Ubuntu and Mint.")
    return kept, kept_datas, removed, packages


def glibc_needed(files: list[str]) -> str:
    """The newest GNU C library version any of the files asks for, e.g. '2.38'."""
    newest = (0, 0)
    for file in files:
        symbols = subprocess.run(["objdump", "-T", file], capture_output=True, text=True).stdout
        for major, minor in re.findall(r"GLIBC_(\d+)\.(\d+)", symbols):
            newest = max(newest, (int(major), int(minor)))
    return f"{newest[0]}.{newest[1]}"


def _distribution() -> str:
    try:
        text = Path("/etc/os-release").read_text()
        found = re.search(r'^PRETTY_NAME="?([^"\n]+)', text, re.M)
        base = re.search(r'^UBUNTU_CODENAME="?([^"\n]+)', text, re.M)
        return (found.group(1) if found else "Linux") + (f" (Ubuntu {base.group(1)} base)" if base else "")
    except OSError:
        return "Linux"


# ------------------------------------------------------------------------------------------
# The licenses folder
# ------------------------------------------------------------------------------------------

def write_licenses(out: Path, qt_libraries: list[str],
                   system_packages: dict[str, list[str]] | None = None, glibc: str = "") -> None:
    """Fill the folder with the licence texts and THIRD-PARTY-NOTICES.txt. system_packages
    is given for a Linux build: the bundled system libraries by Debian/Ubuntu package."""
    linux = system_packages is not None
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    shutil.copyfile(HERE / "LICENSE", out / "FCD488-Control-LICENSE.txt")

    # Python itself
    places = (Path(sys.base_prefix) / "LICENSE.txt",       # Windows installer
              Path(sys.base_prefix) / "share" / "doc" / f"python{sys.version_info[0]}.{sys.version_info[1]}" / "copyright")
    python_licence = next((p for p in places if p.is_file()), None)
    if python_licence is None:
        sys.exit(f"collect_licenses: no Python licence file in {sys.base_prefix}")
    (out / "Python").mkdir()
    shutil.copyfile(python_licence, out / "Python" / "LICENSE.txt")

    # Qt and Qt for Python: the wheels carry no LGPL text
    shutil.copytree(KEPT_TEXTS / "qt", out / "Qt and Qt for Python")

    packages = bundled_packages()
    qt_packages = [d for d in packages if is_qt(d.metadata["Name"])]
    others = []
    for dist in packages:
        name = dist.metadata["Name"]
        if is_qt(name):
            continue
        files = package_licence_files(dist)
        kept = KEPT_TEXTS / norm(name)
        target = out / name
        if files:
            root = Path(dist.locate_file(""))
            for path in files:
                relative = Path(*[part for part in path.relative_to(root).parts[1:] if part != "licenses"])
                (target / relative).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target / relative)
        elif kept.is_dir():
            shutil.copytree(kept, target)
        else:
            sys.exit(f"collect_licenses: no licence text for {name} {dist.version}: "
                     f"its wheel has none, so put one in third-party-licenses/{norm(name)}/")
        others.append(dist)

    # The PyInstaller bootloader is part of the executable
    try:
        pyinstaller = metadata.distribution("pyinstaller")
        for path in package_licence_files(pyinstaller):
            (out / "PyInstaller").mkdir(exist_ok=True)
            shutil.copyfile(path, out / "PyInstaller" / path.name)
    except metadata.PackageNotFoundError:
        pyinstaller = None

    # Linux: the distribution's copyright file for each bundled system library
    system_lines = []
    if linux:
        (out / "system-libraries").mkdir()
        for package in sorted(system_packages):
            copyright_file = Path("/usr/share/doc") / package / "copyright"
            if not copyright_file.is_file():
                sys.exit(f"collect_licenses: no {copyright_file} for the bundled files "
                         + ", ".join(system_packages[package]))
            shutil.copyfile(copyright_file, out / "system-libraries" / f"{package}.txt")
            version = subprocess.run(["dpkg-query", "-W", "-f", "${Version}\n", package],     # one line
                                     capture_output=True, text=True).stdout.split("\n")[0]    # per architecture
            files = sorted(set(system_packages[package]))
            shown = ", ".join(files[:4]) + (f" and {len(files) - 4} more" if len(files) > 4 else "")
            system_lines.append(f"  {package} {version}: {shown}")

    qt_version = next((d.version for d in qt_packages if norm(d.metadata["Name"]) == "pyside6"), "?")
    shiboken_version = next((d.version for d in qt_packages if norm(d.metadata["Name"]) == "shiboken6"), "?")
    qt_list = "  Qt libraries included: " + (", ".join("Qt " + name for name in qt_libraries) or "(none found)") + ","
    if linux:
        lines = [
            f"FCD488 Control {app_version()} for Linux: software by others in this program",
            "",
            "FCD488 Control itself is Copyright (c) 2026 Starlight Photonics, under the MIT License",
            "(FCD488-Control-LICENSE.txt). Source code: https://github.com/kcriqui/fcd488-control",
            "",
            "The program was packaged with PyInstaller into one file, which holds the software",
            "below, unmodified, each under its own licence. The licence texts are in this folder",
            "(a copy of the folder is inside the file). The program's source code includes the",
            "recipe for this build (build_linux.sh), so it can be rebuilt with other versions of",
            "these libraries.",
            "",
            f"Qt {qt_version} and Qt for Python (PySide6 {qt_version}, Shiboken6 {shiboken_version})",
            "  Copyright (c) The Qt Company Ltd. and other contributors. https://www.qt.io",
            "  Used under the GNU Lesser General Public License, version 3: see",
            '  "Qt and Qt for Python/LGPL-3.0.txt". It adds to the GNU General Public License,',
            "  version 3, which is GPL-3.0.txt in the same folder.",
            qt_list,
            "  with their plugins for X11 and Wayland desktops.",
            "  Source code: https://download.qt.io/official_releases/qt/ and",
            "  https://download.qt.io/official_releases/QtForPython/",
            "  Qt contains code by third parties: https://doc.qt.io/qt-6/licenses-used-in-qt.html",
            "",
            f"Python {sys.version.split()[0]}",
            "  Copyright (c) Python Software Foundation. PSF License: see Python/LICENSE.txt.",
            "  Source code: https://www.python.org/downloads/source/",
            "",
        ]
    else:
        lines = [
            f"FCD488 Control {app_version()} for Windows: software by others in this folder",
            "",
            "FCD488 Control itself is Copyright (c) 2026 Starlight Photonics, under the MIT License",
            "(FCD488-Control-LICENSE.txt). Source code: https://github.com/kcriqui/fcd488-control",
            "",
            "The program was packaged with PyInstaller. The _internal folder holds the software",
            "below, unmodified, each under its own licence. The licence texts are in this folder.",
            "",
            f"Qt {qt_version} and Qt for Python (PySide6 {qt_version}, Shiboken6 {shiboken_version})",
            "  Copyright (c) The Qt Company Ltd. and other contributors. https://www.qt.io",
            "  Used under the GNU Lesser General Public License, version 3: see",
            '  "Qt and Qt for Python\\LGPL-3.0.txt". It adds to the GNU General Public License,',
            "  version 3, which is GPL-3.0.txt in the same folder.",
            qt_list,
            "  with their plugins. They are separate DLL files in _internal\\PySide6 and",
            "  _internal\\shiboken6, so they can be replaced by other builds of the same version.",
            "  Source code: https://download.qt.io/official_releases/qt/ and",
            "  https://download.qt.io/official_releases/QtForPython/",
            "  Qt contains code by third parties: https://doc.qt.io/qt-6/licenses-used-in-qt.html",
            "  _internal\\PySide6\\opengl32sw.dll, if present, is the Mesa 3D software renderer that",
            "  comes with Qt: https://docs.mesa3d.org/license.html",
            "",
            f"Python {sys.version.split()[0]}",
            "  Copyright (c) Python Software Foundation. PSF License: see Python\\LICENSE.txt, which",
            "  also covers the libraries built into Python for Windows (OpenSSL, bzip2, libffi and",
            "  others). Source code: https://www.python.org/downloads/source/",
            "",
        ]
    for dist in others:
        name = dist.metadata["Name"]
        licence = dist.metadata.get("License-Expression") or next(
            (c.split(" :: ")[-1] for c in dist.metadata.get_all("Classifier") or [] if c.startswith("License ::")),
            "")
        home = dist.metadata.get("Home-page") or next(
            (u.split(",", 1)[1].strip() for u in dist.metadata.get_all("Project-URL") or []
             if u.split(",", 1)[0].strip().lower() in ("homepage", "home", "source", "repository")), "")
        lines += [f"{name} {dist.version}",
                  f"  {licence + ': see' if licence else 'See'} the folder {name}." + (f" {home}" if home else ""), ""]
    if pyinstaller is not None:
        sep = "/" if linux else "\\"
        lines += [f"PyInstaller {pyinstaller.version} (its bootloader is part of the executable)",
                  "  GPL version 2 or later, with an exception that allows distributing programs built",
                  f"  with it under any licence: see PyInstaller{sep}COPYING.txt. https://pyinstaller.org", ""]
    if linux:
        lines += [f"Libraries from {_distribution()}, the system this program was built on",
                  "  Each is under its own licence: the folder system-libraries has the distribution's",
                  "  copyright file for every package below, and the distribution publishes the source",
                  "  code of each (apt source <package>).",
                  *system_lines, ""]
        if glibc:
            lines += [f"The program needs the GNU C library (glibc) {glibc} or newer on the computer it runs on.", ""]
    else:
        lines += ["Microsoft Visual C++ runtime (VCRUNTIME140*.dll, MSVCP140*.dll)",
                  "  Copyright (c) Microsoft Corporation. Redistributed as Microsoft permits for programs",
                  "  built with Visual Studio.", ""]
    (out / "THIRD-PARTY-NOTICES.txt").write_text("\n".join(lines), encoding="utf-8")


def main() -> None:
    if len(sys.argv) != 2 or not Path(sys.argv[1]).is_dir():
        sys.exit('usage: python collect_licenses.py "dist\\FCD488 Control"')
    folder = Path(sys.argv[1]).resolve()
    removed = remove_unused_qt(folder)
    out = folder / "licenses"
    write_licenses(out, sorted(p.stem[3:] for p in (folder / "_internal" / "PySide6").glob("Qt6*.dll")))
    print(f"collect_licenses: removed {len(removed)} unused Qt files"
          + (": " + ", ".join(removed) if removed else ""))
    print(f"collect_licenses: wrote {sum(1 for p in out.rglob('*') if p.is_file())} files to {out}")


if __name__ == "__main__":
    main()
