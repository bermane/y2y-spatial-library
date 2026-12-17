<#
    Y2Y Spatial Library - switch the code to a release
    ---------------------------------------------------
    Fetches the release tags from GitHub and checks out the newest one
    (vX.Y.Z), or the one named with -Version. Code that has been merged on
    GitHub but not yet released is never installed.

    You normally do not run this yourself: scripts\setup_windows.ps1 and
    scripts\update_windows.ps1 call it. Run from the repository root.

    After it runs, git reports "HEAD detached at vX.Y.Z". That is expected:
    the folder holds exactly that release.

    NOTE: this does NOT touch your data (library/, inventory/, queue/).
#>

param(
    [string]$Version = ""
)

$ErrorActionPreference = "Stop"

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    Write-Host "ERROR: git was not found. Install Git for Windows (see ONBOARDING_WINDOWS.md), reopen PowerShell and try again." -ForegroundColor Red
    exit 1
}

# --- 1. Refuse to switch over edited code files ------------------------------
$edited = @(git status --porcelain --untracked-files=no)
if ($LASTEXITCODE -ne 0) {
    Write-Host "ERROR: this folder is not the y2y-spatial-library code folder. cd into it first." -ForegroundColor Red
    exit 1
}
if ($edited.Count -gt 0) {
    Write-Host "ERROR: some code files in this folder have been edited:" -ForegroundColor Red
    $edited | ForEach-Object { Write-Host "    $_" }
    Write-Host "Nothing was changed. Send this message to Ethan." -ForegroundColor Yellow
    exit 1
}

# --- 2. Fetch the release tags ------------------------------------------------
# The repository moved to the earthlineanalytics account. Repoint older clones.
$originUrl = (git remote get-url origin 2>$null)
if ($originUrl -match "github\.com[:/]bermane/y2y-spatial-library") {
    git remote set-url origin "https://github.com/earthlineanalytics/y2y-spatial-library.git"
}
Write-Host "Checking GitHub for releases ..." -ForegroundColor Cyan
git fetch --quiet --tags origin
if ($LASTEXITCODE -ne 0) {
    Write-Host "ERROR: could not reach GitHub. Check the internet connection and try again. Nothing was changed." -ForegroundColor Red
    exit 1
}

# Release tags look like v0.9.1. Other tags (for example v0.1-xlsx) are ignored.
$releases = @(git tag --list "v*" |
    Where-Object { $_ -match '^v\d+\.\d+\.\d+$' } |
    Sort-Object { [version]$_.Substring(1) })
if ($releases.Count -eq 0) {
    Write-Host "ERROR: no release tags (vX.Y.Z) were found. Nothing was changed." -ForegroundColor Red
    exit 1
}

# --- 3. Pick the release -------------------------------------------------------
if ($Version) {
    $target = $Version
    if ($target -notmatch '^v') { $target = "v$target" }
    if ($releases -notcontains $target) {
        Write-Host "ERROR: there is no release $target. Nothing was changed." -ForegroundColor Red
        Write-Host ("Releases: {0}" -f ($releases -join ", ")) -ForegroundColor Yellow
        exit 1
    }
}
else {
    $target = $releases[-1]
}

# --- 4. Check it out -----------------------------------------------------------
$before = (git rev-parse HEAD)
git -c advice.detachedHead=false checkout --quiet $target
if ($LASTEXITCODE -ne 0) {
    Write-Host "ERROR: could not switch the code to $target. Send this message to Ethan." -ForegroundColor Red
    exit 1
}
$after = (git rev-parse HEAD)

if ($before -eq $after) {
    Write-Host "The code is already at release $target." -ForegroundColor Green
}
else {
    Write-Host "The code is now at release $target." -ForegroundColor Green
}
exit 0
