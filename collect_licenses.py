"""Finish a Windows build folder: take out the Qt parts the program doesn't use and add the
licence texts of everything that is left. build_exe.bat runs it after PyInstaller:

    python collect_licenses.py "dist\\FCD488 Control"

Why parts are taken out: PyInstaller bundles every Qt plugin that Qt GUI could load, and one
of them is the Qt Virtual Keyboard, which Qt offers under the GPL only (not the LGPL). The
program doesn't use it, nor Qt PDF, Qt QML or Qt Quick, which come along with it. The build
fails if a Qt library is left that isn't on the list below, so a newer PySide6 can't add one
unnoticed.

The licence texts go into the folder "licenses" next to the exe: each package's own files
where its wheel has them, otherwise the copy kept in third-party-licenses/. A package with
neither stops the build. Standard library only.
"""

from __future__ import annotations

import re
import shutil
import sys
from importlib import metadata
from pathlib import Path

HERE = Path(__file__).resolve().parent
KEPT_TEXTS = HERE / "third-party-licenses"

# Qt libraries the program (or pyqtgraph) uses; all are offered under the LGPL v3.
QT_USED = {"Core", "Gui", "Widgets", "Svg", "OpenGL", "OpenGLWidgets", "Network", "Test"}
# Bundled by PyInstaller but not used; paths under _internal/PySide6.
QT_UNUSED = ("Qt6VirtualKeyboard*.dll", "plugins/platforminputcontexts/qtvirtualkeyboardplugin.dll",
             "Qt6Pdf*.dll", "plugins/imageformats/qpdf.dll",
             "Qt6Quick*.dll", "Qt6Qml*.dll")
QT_NEVER = ("virtualkeyboard", "qt6pdf", "qpdf", "qt6quick", "qt6qml")   # must not be left, in any file name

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


def main() -> None:
    if len(sys.argv) != 2 or not Path(sys.argv[1]).is_dir():
        sys.exit('usage: python collect_licenses.py "dist\\FCD488 Control"')
    folder = Path(sys.argv[1]).resolve()
    removed = remove_unused_qt(folder)

    out = folder / "licenses"
    if out.exists():
        shutil.rmtree(out)
    out.mkdir()
    shutil.copyfile(HERE / "LICENSE", out / "FCD488-Control-LICENSE.txt")

    # Python itself
    places = (Path(sys.base_prefix) / "LICENSE.txt",       # Windows installer
              Path(sys.base_prefix) / "share" / "doc" / f"python{sys.version_info[0]}.{sys.version_info[1]}" / "copyright")
    python_licence = next((p for p in places if p.is_file()), None)
    if python_licence is None:
        sys.exit(f"collect_licenses: no Python LICENSE.txt in {sys.base_prefix}")
    (out / "Python").mkdir()
    shutil.copyfile(python_licence, out / "Python" / "LICENSE.txt")

    # Qt and Qt for Python: the wheels carry no LGPL text
    qt_out = out / "Qt and Qt for Python"
    shutil.copytree(KEPT_TEXTS / "qt", qt_out)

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

    # The PyInstaller bootloader is part of the exe
    try:
        pyinstaller = metadata.distribution("pyinstaller")
        for path in package_licence_files(pyinstaller):
            (out / "PyInstaller").mkdir(exist_ok=True)
            shutil.copyfile(path, out / "PyInstaller" / path.name)
    except metadata.PackageNotFoundError:
        pyinstaller = None

    qt_dir = folder / "_internal" / "PySide6"
    qt_libraries = sorted(p.stem[3:] for p in qt_dir.glob("Qt6*.dll"))
    qt_version = next((d.version for d in qt_packages if norm(d.metadata["Name"]) == "pyside6"), "?")
    shiboken_version = next((d.version for d in qt_packages if norm(d.metadata["Name"]) == "shiboken6"), "?")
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
        "  Qt libraries included: " + (", ".join("Qt " + name for name in qt_libraries) or "(none found)") + ",",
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
        lines += [f"PyInstaller {pyinstaller.version} (its bootloader is part of FCD488 Control.exe)",
                  "  GPL version 2 or later, with an exception that allows distributing programs built",
                  "  with it under any licence: see PyInstaller\\COPYING.txt. https://pyinstaller.org", ""]
    lines += ["Microsoft Visual C++ runtime (VCRUNTIME140*.dll, MSVCP140*.dll)",
              "  Copyright (c) Microsoft Corporation. Redistributed as Microsoft permits for programs",
              "  built with Visual Studio.", ""]
    (out / "THIRD-PARTY-NOTICES.txt").write_text("\n".join(lines), encoding="utf-8")

    print(f"collect_licenses: removed {len(removed)} unused Qt files"
          + (": " + ", ".join(removed) if removed else ""))
    print(f"collect_licenses: wrote {sum(1 for p in out.rglob('*') if p.is_file())} files to {out}")


if __name__ == "__main__":
    main()
