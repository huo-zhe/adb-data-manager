@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\pythonw.exe" goto no_venv
start "" ".venv\Scripts\pythonw.exe" app.py
exit /b 0

:no_venv
echo Virtual environment not found. Please run install.bat first.
pause
exit /b 1