$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    Write-Host 'Run install_and_run_windows.bat first.'
    exit 1
}
& $python collector/windows_launcher.py @args
if ($LASTEXITCODE -ne 0) {
    Read-Host 'Startup failed. Press Enter to exit'
    exit 1
}
