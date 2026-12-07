# Builds dist\ApproachManager\ (program folder) and dist\ApproachManager-Setup-<version>.exe.
# Run from anywhere:  powershell -ExecutionPolicy Bypass -File installer\build.ps1
# Needs: Python with PyInstaller, Inno Setup 6 (winget install JRSoftware.InnoSetup --scope user).
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root

$version = python -c "import approach_manager as am; print(am.VERSION)"
$work = Join-Path $env:TEMP "ApproachManager-build"   # not .\build - that folder holds procedure JSONs

# defaults.json (optional) ships inside the exe: {"update_source": "github:owner/repo"} so a fresh install downloads the library
$extra = @(); if (Test-Path defaults.json) { $extra = @("--add-data", "$root\defaults.json;.") }
# pymupdf + numpy are bundled for the in-app chart viewer (chart_viewer.py, Night mode)
# --onedir, not --onefile: a one-file exe unpacks itself to %TEMP% (and gets virus-scanned) on every launch - slow start
python -m PyInstaller --noconfirm --onedir --windowed --name ApproachManager @extra --collect-data sv_ttk `
    --distpath dist --workpath "$work\work" --specpath "$work" `
    --exclude-module matplotlib --exclude-module PIL --exclude-module scipy `
    --exclude-module tifffile --exclude-module imagecodecs --exclude-module openpyxl `
    --hidden-import pymupdf --hidden-import numpy `
    approach_manager_gui.pyw
if ($LASTEXITCODE) { throw "PyInstaller failed" }

$iscc = @("$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe", "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
          "$env:ProgramFiles\Inno Setup 6\ISCC.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) { throw "Inno Setup 6 not found - winget install JRSoftware.InnoSetup --scope user" }
& $iscc /Qp "/DAppVersion=$version" "installer\ApproachManager.iss"
if ($LASTEXITCODE) { throw "Inno Setup failed" }

Write-Host "`nBuilt dist\ApproachManager-Setup-$version.exe"
