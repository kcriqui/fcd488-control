@echo off
rem Builds the Windows program into .\dist:
rem   dist\FCD488 Control\              the program folder: run "FCD488 Control.exe" in it
rem   dist\FCD488-Control-windows.zip   that folder zipped, for passing on
rem Run from this folder. Needs Python 3.10+ on PATH.
rem
rem A folder (--onedir), not a single-file exe (--onefile), on purpose: a single-file exe
rem runs as two processes, and Windows then restarts or shuts down without any warning
rem while the laser is on (see shutdown_guard.py).
rem
rem collect_licenses.py then takes out the Qt parts the program doesn't use (one of them is
rem GPL-only) and adds the "licenses" folder with the licence texts of everything bundled.
cd /d "%~dp0"
python -m venv .build-venv || exit /b 1
call .build-venv\Scripts\activate.bat
python -m pip install -q -r requirements.txt pyinstaller || exit /b 1
pyinstaller --noconfirm --onedir --windowed --name "FCD488 Control" fcd488_control.py || exit /b 1
python collect_licenses.py "dist\FCD488 Control" || exit /b 1
if exist "dist\FCD488-Control-windows.zip" del "dist\FCD488-Control-windows.zip"
tar -a -c -f "dist\FCD488-Control-windows.zip" -C dist "FCD488 Control" || exit /b 1
echo.
echo Built: %~dp0dist\FCD488 Control\FCD488 Control.exe
echo Zip:   %~dp0dist\FCD488-Control-windows.zip
