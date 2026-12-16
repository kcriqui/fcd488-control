# Licence texts for the Windows build

`collect_licenses.py` (run by `build_exe.bat`) puts the licence texts of everything in a Windows build into its `licenses` folder. Most packages carry their own licence files, which it copies from the build environment. The texts here are for the ones whose wheels carry none:

- `qt/`: the GNU LGPL version 3 and the GNU GPL version 3 it adds to, for Qt and Qt for Python (PySide6, Shiboken6). Unchanged copies of the texts published by the Free Software Foundation.
- `pyserial/`: `LICENSE.txt` from the pySerial 3.5 source distribution.

The program's own licence is [LICENSE](../LICENSE) (MIT). Nothing in this folder applies to the program's source code.
