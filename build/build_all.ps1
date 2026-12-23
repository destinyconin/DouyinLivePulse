# ============================================================================
# One-Click Build Script: PyInstaller (.exe) + Portable (.zip) + Inno Setup (Setup.exe)
# Usage: powershell -ExecutionPolicy Bypass -File .\build\build_all.ps1
# ============================================================================

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

# Extract APP_VERSION dynamically from app/__init__.py
$InitContent = Get-Content "$Root\app\__init__.py" -Raw
if ($InitContent -match 'APP_VERSION\s*=\s*"([^"]+)"') {
    $Version = $Matches[1]
} else {
    throw "Could not extract APP_VERSION from app/__init__.py!"
}
Write-Host "Building DouyinLivePulse v$Version for Windows x64..." -ForegroundColor Cyan

Write-Host "[1/4] Cleaning previous build artifacts..." -ForegroundColor Cyan
if (Test-Path "$Root\dist\DouyinLivePulse") { Remove-Item -Recurse -Force "$Root\dist\DouyinLivePulse" }
if (Test-Path "$Root\build\douyin_live") { Remove-Item -Recurse -Force "$Root\build\douyin_live" }
New-Item -ItemType Directory -Force -Path "$Root\release" | Out-Null
Get-ChildItem "$Root\release\DouyinLivePulse_*" -ErrorAction SilentlyContinue | Remove-Item -Force

Write-Host "[2/4] Building DouyinLivePulse.exe via PyInstaller..." -ForegroundColor Cyan
pyinstaller --clean --noconfirm "$Root\build\douyin_live.spec"
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed with exit code $LASTEXITCODE"
}

$ExePath = "$Root\dist\DouyinLivePulse\DouyinLivePulse.exe"
if (-not (Test-Path $ExePath)) {
    throw "Expected executable not found at $ExePath"
}
Write-Host "    Built executable: $ExePath" -ForegroundColor Green

Write-Host "[3/4] Packaging Portable ZIP archive..." -ForegroundColor Cyan
$PortableZip = "$Root\release\DouyinLivePulse_Portable_v${Version}_win64.zip"
if (Test-Path $PortableZip) { Remove-Item -Force $PortableZip }
Compress-Archive -Path "$Root\dist\DouyinLivePulse" -DestinationPath $PortableZip -CompressionLevel Optimal
Write-Host "    Built portable archive: $PortableZip" -ForegroundColor Green

Write-Host "[4/4] Compiling Windows Installer Setup.exe via Inno Setup 6..." -ForegroundColor Cyan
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
    Write-Host "Portable build is ready at: $PortableZip" -ForegroundColor Yellow
    exit 0
}

& $Iscc "/DMyAppVersion=$Version" "$Root\build\installer.iss"
if ($LASTEXITCODE -ne 0) {
    throw "Inno Setup compilation failed with exit code $LASTEXITCODE"
}

$SetupExe = Get-ChildItem "$Root\release\DouyinLivePulse_Setup_*.exe" | Sort-Object LastWriteTime -Descending | Select-Object -First 1
Write-Host "    Built installer: $($SetupExe.FullName) ($([Math]::Round($SetupExe.Length / 1MB, 2)) MB)" -ForegroundColor Green
