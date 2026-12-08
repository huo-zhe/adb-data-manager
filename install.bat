@echo off
setlocal
cd /d "%~dp0"

echo [ADB Data Manager] install / repair dependencies
echo.

if exist ".venv\Scripts\python.exe" goto have_venv
echo Creating virtual environment .venv ...
py -m venv .venv
if not exist ".venv\Scripts\python.exe" python -m venv .venv
if not exist ".venv\Scripts\python.exe" goto no_python
:have_venv

echo Installing PySide6 ...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
if errorlevel 1 goto pip_fail

echo.
echo Done. Double-click run.bat to start.
pause
exit /b 0

:no_python
echo ERROR: Python not found. Install Python 3.9+ first.
pause
exit /b 1

:pip_fail
echo ERROR: pip install failed. Check network or the mirror.
pause
exit /b 1