<#
    Y2Y Spatial Library - Windows update
    -------------------------------------
    Installs the latest RELEASE of the code (the newest vX.Y.Z tag on GitHub)
    and reconciles dependencies. Code that Ethan has merged on GitHub but not
    yet released is not installed.

    Run from the repository root whenever Ethan announces a new release:

        cd C:\Y2Y\y2y-spatial-library
        powershell -ExecutionPolicy Bypass -File .\scripts\update_windows.ps1

    To go back to an earlier release, name it:

        powershell -ExecutionPolicy Bypass -File .\scripts\update_windows.ps1 -Version v0.9.0

    Do not update with "git pull" or GitHub Desktop: this script is the only
    update step. Because the package is installed "editable" (pip install -e .),
    switching the code to a release makes it live immediately. The pip step
    below only does real work when a release changed the *dependencies*; it is
    safe to run every time.

    NOTE: this does NOT touch your data (library/, inventory/, queue/). Those
    live outside git and are never modified by an update.
#>

param(
    [string]$Version = ""
)

$ErrorActionPreference = "Stop"

Write-Host "=== Y2Y Spatial Library - update ===" -ForegroundColor Cyan

# --- 1. Switch the code to the latest release (or the one asked for) --------
& "$PSScriptRoot\use_release.ps1" -Version $Version
if ($LASTEXITCODE -ne 0) {
    Write-Host "Update stopped. The installed version is unchanged." -ForegroundColor Yellow
    exit 1
}

# --- 2. Reconcile dependencies ---------------------------------------------
$venvPython = ".\.venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    Write-Host "ERROR: .venv not found. Run scripts\setup_windows.ps1 first." -ForegroundColor Red
    exit 1
}
Write-Host "Reconciling dependencies (only does work if they changed) ..." -ForegroundColor Cyan
& $venvPython -m pip install -e ".[dev]" -c constraints-windows.txt
if ($LASTEXITCODE -ne 0) {
    Write-Host "ERROR: the dependency install failed. Send the output above to Ethan." -ForegroundColor Red
    exit 1
}

# --- 3. Smoke test ----------------------------------------------------------
Write-Host "-- CLI smoke --" -ForegroundColor Cyan
& $venvPython -m pipeline --help | Select-Object -First 3
Write-Host "-- Installed version --" -ForegroundColor Cyan
& $venvPython -m pipeline --version

Write-Host ""
Write-Host "=== Update complete ===" -ForegroundColor Green
