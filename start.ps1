# Starts FireVision AI under the supervisor (sentinel-django\tools\supervisor.py, in its own window): the Django server
# (API + dashboard on :5291) and the AI service. First it checks that setup was completed (.env, both virtual environments, the
# SQL Server service, the database and all its tables), then it waits until both services are ready, or says why not
# (sentinel-django\tools\control.py). A second start while it is running changes nothing.
# Usage (PowerShell, in the project folder):   .\start.ps1            add -Simulator for the fire demo.   Stop: .\stop.ps1
# If scripts are blocked:                      powershell -ExecutionPolicy Bypass -File .\start.ps1
# -Django is still accepted (older guides use it); Django is the only server now.
param([switch]$Simulator, [switch]$Django)
$control = Join-Path $PSScriptRoot 'sentinel-django\tools\control.py'
$python = Join-Path $PSScriptRoot 'sentinel-django\.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $control)) { Write-Host "sentinel-django\tools\control.py is missing: run start.ps1 from the project folder." -ForegroundColor Red; exit 1 }
if (-not (Test-Path -LiteralPath $python)) { Write-Host "sentinel-django\.venv is missing: setup is not complete. Run .\setup.ps1 first." -ForegroundColor Red; exit 1 }
& $python -c "pass"
if ($LASTEXITCODE -ne 0) { Write-Host "The Python that sentinel-django\.venv was made with is missing or broken. Run .\setup.ps1: it makes the environment again." -ForegroundColor Red; exit 1 }
$arguments = @('start')
if ($Simulator) { $arguments += '--simulator' }
& $python $control @arguments
exit $LASTEXITCODE
