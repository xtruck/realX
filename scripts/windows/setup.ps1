<#
.SYNOPSIS
  One-click Windows installer for realX (Desktop + Start Menu shortcuts, no admin required).
.DESCRIPTION
  Reuses an existing working .venv or installs into %LOCALAPPDATA%\realX\venv,
  fetches verified local models, and creates Desktop + Start Menu app shortcuts
  for both realX Studio and realX Cloud GPU, plus an Uninstaller shortcut.
#>
[CmdletBinding()]
param(
  [switch]$Uninstall,
  [switch]$SkipModels,
  [switch]$DryRun
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$repo = (Resolve-Path (Join-Path $here '..\..')).Path
$desktop = [Environment]::GetFolderPath('Desktop')
$startMenuDir = Join-Path ([Environment]::GetFolderPath('Programs')) 'realX'
$defaultVenv = Join-Path $env:LOCALAPPDATA 'realX\venv'

function Make-Shortcut([string]$Path, [string]$Target, [string]$Arguments, [string]$Desc) {   # not "$Args": that name is a built-in variable and comes out empty
  if ($DryRun) { Write-Host "[dry-run] shortcut: $Path -> $Target $Arguments"; return }
  $sh = New-Object -ComObject WScript.Shell
  $s = $sh.CreateShortcut($Path)
  $s.TargetPath = $Target
  $s.Arguments = $Arguments
  $s.WorkingDirectory = $here
  $s.WindowStyle = 7
  $s.Description = $Desc
  $s.Save()
}

if ($Uninstall) {
  foreach ($p in @(
    (Join-Path $desktop 'realX.lnk'),
    (Join-Path $desktop 'realX Cloud GPU.lnk')
  )) {
    if (Test-Path $p) {
      if ($DryRun) { Write-Host "[dry-run] remove: $p" } else { Remove-Item $p -Force }
    }
  }
  if (Test-Path $startMenuDir) {
    if ($DryRun) { Write-Host "[dry-run] remove: $startMenuDir" } else { Remove-Item $startMenuDir -Recurse -Force }
  }
  Write-Host 'realX shortcuts removed.'
  exit 0
}

# 1. Reuse existing working venv (.venv or D:\realx-venv) or create %LOCALAPPDATA%\realX\venv
$repoVenv = Join-Path $repo '.venv'
$venvCandidates = @($repoVenv, 'D:\realx-venv', $defaultVenv)
$chosenVenv = $null
foreach ($c in $venvCandidates) {
  $rx = Join-Path $c 'Scripts\realx.exe'
  if (Test-Path $rx) {
    try { & $rx --help *> $null; if ($LASTEXITCODE -eq 0) { $chosenVenv = $c; break } } catch {}
  }
}

if (-not $chosenVenv) {
  $chosenVenv = $defaultVenv
  $installArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', (Join-Path $here 'install.ps1'), '-VenvPath', $chosenVenv)
  if ($SkipModels) { $installArgs += '-SkipModels' }
  if ($DryRun) { $installArgs += '-DryRun' }
  & powershell @installArgs
  if ($LASTEXITCODE -ne 0) { throw "install.ps1 failed with exit code $LASTEXITCODE" }
} else {
  Write-Host "Using existing realX environment: $chosenVenv"
  if (-not $SkipModels -and -not $DryRun) {
    $rx = Join-Path $chosenVenv 'Scripts\realx.exe'
    & $rx models fetch
  }
}

# 2. Desktop + Start Menu shortcuts
if (-not $DryRun -and -not (Test-Path $startMenuDir)) {
  New-Item -ItemType Directory -Path $startMenuDir | Out-Null
}
$psExe = 'powershell.exe'
$appScript = Join-Path $here 'realX-app.ps1'
$setupScript = Join-Path $here 'setup.ps1'

Make-Shortcut (Join-Path $desktop 'realX.lnk') $psExe "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$appScript`"" 'realX Local Studio'
Make-Shortcut (Join-Path $desktop 'realX Cloud GPU.lnk') $psExe "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$appScript`" -Cloud" 'realX Cloud GPU 4K Studio'

Make-Shortcut (Join-Path $startMenuDir 'realX Studio.lnk') $psExe "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$appScript`"" 'realX Local Studio'
Make-Shortcut (Join-Path $startMenuDir 'realX Cloud GPU.lnk') $psExe "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$appScript`" -Cloud" 'realX Cloud GPU 4K Studio'
Make-Shortcut (Join-Path $startMenuDir 'Uninstall realX.lnk') $psExe "-NoProfile -ExecutionPolicy Bypass -File `"$setupScript`" -Uninstall" 'Remove realX shortcuts'

Write-Host 'realX installed! Shortcuts created on Desktop and Start Menu.'
