<#
.SYNOPSIS
  Build a standalone Windows portable package (dist\realx + dist\realX-windows-x64.zip)
  and optional Inno Setup installer (dist\realX-Setup-0.2.1.exe).
#>
[CmdletBinding()]
param(
  [switch]$SkipWebBuild,
  [switch]$SkipNativeBuild,
  [switch]$SkipZip,
  [switch]$AllowMissingNative
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$pyinstaller = Join-Path $repo '.venv\Scripts\pyinstaller.exe'
if (-not (Test-Path $pyinstaller)) {
  throw "PyInstaller not found at $pyinstaller. Run: .\.venv\Scripts\python -m pip install pyinstaller"
}

if (-not $SkipWebBuild -and (Get-Command npm -ErrorAction SilentlyContinue)) {
  Write-Host '==> [1/4] Building webapp bundles...'
  Push-Location (Join-Path $repo 'webapp')
  try {
    & npm run build
    if ($LASTEXITCODE -ne 0) { throw "npm run build failed ($LASTEXITCODE)" }
  } finally { Pop-Location }
}

if (-not $SkipNativeBuild) {
  $vsw = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
  if (Test-Path $vsw) {
    $vs = & $vsw -latest -products * -property installationPath
    $vcvars = Join-Path $vs 'VC\Auxiliary\Build\vcvars64.bat'
    if ($vs -and (Test-Path $vcvars)) {
      Write-Host '==> [2/4] Building native/vcam_mf (MSVC x64 Release)...'
      $mfSrc = Join-Path $repo 'native\vcam_mf'
      $mfBld = Join-Path $mfSrc 'build'
      & cmd /c "`"$vcvars`" && cmake -S `"$mfSrc`" -B `"$mfBld`" && cmake --build `"$mfBld`" --config Release"
      if ($LASTEXITCODE -ne 0) { throw "native/vcam_mf build failed ($LASTEXITCODE)" }
    }
  }
}

Write-Host '==> [3/4] Packaging standalone realx.exe via PyInstaller...'
Push-Location $repo
try {
  & $pyinstaller --noconfirm --clean (Join-Path $PSScriptRoot 'realx.spec')
  if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed ($LASTEXITCODE)" }
} finally { Pop-Location }

$distDir = Join-Path $repo 'dist\realx'
$distExe = Join-Path $distDir 'realx.exe'
if (-not (Test-Path $distExe)) { throw "Expected $distExe was not created" }

# Place launcher scripts at the root of dist\realx right next to realx.exe (PyInstaller 6 puts datas under _internal\)
Copy-Item (Join-Path $PSScriptRoot 'realX-app.ps1') $distDir -Force
Copy-Item (Join-Path $PSScriptRoot 'realX-app.cmd') $distDir -Force
Copy-Item (Join-Path $PSScriptRoot 'Register-realX-Camera.cmd') $distDir -Force

Write-Host '==> [4/4] Smoke-testing packaged realx.exe...'
& $distExe --version
if ($LASTEXITCODE -ne 0) { throw "realx.exe --version failed" }
& $distExe selftest
if ($LASTEXITCODE -ne 0) { throw "realx.exe selftest failed" }
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $distDir 'realX-app.ps1') -Check -Port 8799
if ($LASTEXITCODE -ne 0) { throw "packaged realX-app.ps1 -Check failed" }

if (-not $AllowMissingNative) {
  foreach ($mfFile in @('_internal\vcam_mf\realx_vcam_mf.dll', '_internal\vcam_mf\realx_vcam_register.exe')) {
    if (-not (Test-Path (Join-Path $distDir $mfFile))) {
      throw "Missing native virtual camera binary: $mfFile (build native/vcam_mf first or pass -AllowMissingNative)"
    }
  }
}

if (-not $SkipZip) {
  $zipPath = Join-Path $repo 'dist\realX-windows-x64.zip'
  if (Test-Path $zipPath) { Remove-Item $zipPath -Force }
  Compress-Archive -Path "$distDir\*" -DestinationPath $zipPath -CompressionLevel Optimal
  Write-Host "Portable package created: $zipPath"
}

$iscc = Get-Command iscc -ErrorAction SilentlyContinue
if ($iscc) {
  Write-Host '==> Building Inno Setup installer...'
  & $iscc.Source (Join-Path $PSScriptRoot 'realx-installer.iss')
  if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed ($LASTEXITCODE)" }
} else {
  Write-Host 'Note: Inno Setup (iscc.exe) not installed; skipped .exe installer build (portable ZIP is ready).'
}
