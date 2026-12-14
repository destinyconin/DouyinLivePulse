# ============================================================================
# One-Click Build Script: PyInstaller (.exe) + Inno Setup (Setup.exe)
# Usage: powershell -ExecutionPolicy Bypass -File .\build\build_all.ps1
# ============================================================================

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

Write-Host "[1/3] Cleaning previous build artifacts..." -ForegroundColor Cyan
if (Test-Path "$Root\dist\DouyinLivePulse") { Remove-Item -Recurse -Force "$Root\dist\DouyinLivePulse" }
if (Test-Path "$Root\build\douyin_live") { Remove-Item -Recurse -Force "$Root\build\douyin_live" }
New-Item -ItemType Directory -Force -Path "$Root\release" | Out-Null

Write-Host "[2/3] Building DouyinLivePulse.exe via PyInstaller..." -ForegroundColor Cyan
pyinstaller --clean --noconfirm "$Root\build\douyin_live.spec"
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed with exit code $LASTEXITCODE"
}

$ExePath = "$Root\dist\DouyinLivePulse\DouyinLivePulse.exe"
if (-not (Test-Path $ExePath)) {
    throw "Expected executable not found at $ExePath"
}
Write-Host "    Built executable: $ExePath" -ForegroundColor Green

Write-Host "[3/3] Compiling Windows Installer Setup.exe via Inno Setup 6..." -ForegroundColor Cyan
$IsccCandidates = @(
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
    "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    "C:\Program Files\Inno Setup 6\ISCC.exe"
)
$Iscc = $IsccCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $Iscc) {
    $cmd = Get-Command iscc -ErrorAction SilentlyContinue
    if ($cmd) { $Iscc = $cmd.Source }
}

if (-not $Iscc) {
    Write-Warning "Inno Setup 6 (ISCC.exe) not found! Install via: winget install JRSoftware.InnoSetup"
    Write-Host "Portable folder build is ready at: $Root\dist\DouyinLivePulse\" -ForegroundColor Yellow
    exit 0
}

& $Iscc "$Root\build\installer.iss"
if ($LASTEXITCODE -ne 0) {
    throw "Inno Setup compilation failed with exit code $LASTEXITCODE"
}

$SetupExe = Get-ChildItem "$Root\release\DouyinLivePulse_Setup_*.exe" | Sort-Object LastWriteTime -Descending | Select-Object -First 1
Write-Host "    Built installer: $($SetupExe.FullName) ($([Math]::Round($SetupExe.Length / 1MB, 2)) MB)" -ForegroundColor Green
