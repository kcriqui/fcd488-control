@echo off
rem Builds "FCD488 Control.exe" (single file) into .\dist
rem Run from this folder. Needs Python 3.10+ on PATH.
cd /d "%~dp0"
python -m venv .build-venv || exit /b 1
call .build-venv\Scripts\activate.bat
python -m pip install -q -r requirements.txt pyinstaller || exit /b 1
pyinstaller --noconfirm --onefile --windowed --name "FCD488 Control" fcd488_control.py || exit /b 1
echo.
echo Built: %~dp0dist\FCD488 Control.exe
