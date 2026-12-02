@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
echo === AIOps Windows x64 / Python 3.12 OFFLINE setup ===
echo Extract the ENTIRE ZIP before running. No administrator rights required.
py -3.12 --version >nul 2>&1
if not errorlevel 1 (
  py -3.12 collector\windows_launcher.py --install %*
) else (
  python --version >nul 2>&1
  if errorlevel 1 (
    echo ERROR: Python not found. Python 3.12 x64 must already be installed.
    pause
    exit /b 1
  )
  python collector\windows_launcher.py --install %*
)
if errorlevel 1 (
  echo Setup or startup failed. See the message above and offline-install.log.
  pause
  exit /b 1
)
endlocal
