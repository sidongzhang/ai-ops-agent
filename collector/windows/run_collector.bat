@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
if not exist ".venv\Scripts\python.exe" (
  echo ERROR: Run install_and_run_windows.bat first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" collector\windows_launcher.py %*
if errorlevel 1 (
  pause
  exit /b 1
)
endlocal
