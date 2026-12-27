# Stops FireVision AI: asks the supervisor that start.ps1 started to stop the Django server, the AI service (and the simulator),
# then checks that their ports are free (sentinel-django\tools\control.py). Only that supervisor and what it started are ever
# stopped: no other Python program, and not SQL Server.
# Usage (PowerShell, in the project folder):   .\stop.ps1        If scripts are blocked: powershell -ExecutionPolicy Bypass -File .\stop.ps1
$control = Join-Path $PSScriptRoot 'sentinel-django\tools\control.py'
$python = Join-Path $PSScriptRoot 'sentinel-django\.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $control)) { Write-Host "sentinel-django\tools\control.py is missing: run stop.ps1 from the project folder." -ForegroundColor Red; exit 1 }
if (-not (Test-Path -LiteralPath $python)) { Write-Host "sentinel-django\.venv is missing, so start.ps1 cannot have started anything: nothing to stop." -ForegroundColor Yellow; exit 0 }
& $python -c "pass"
if ($LASTEXITCODE -ne 0) { Write-Host "The Python that sentinel-django\.venv was made with is missing or broken, so nothing was stopped. If the 'FireVision AI - Supervisor' window is open, press Ctrl+C in it. Then run .\setup.ps1." -ForegroundColor Red; exit 1 }
& $python $control stop
exit $LASTEXITCODE
