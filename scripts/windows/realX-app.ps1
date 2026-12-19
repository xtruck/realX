<#
  realX as an app: double-click realX-app.cmd (or the desktop shortcut made by -Shortcut).

  What it does, in order:
    1. finds realx.exe (REALX_EXE, then ..\..\.venv, then %LOCALAPPDATA%\realX\venv, then D:\realx-venv, then PATH);
    2. refuses to start if the port is already taken (another realX is running);
    3. starts the studio on 127.0.0.1 only, hidden, with a fresh random access token for this run;
    4. waits until the server answers, then opens it in an Edge "app" window (no tabs, no address bar);
    5. when you close that window, stops the server it started (and only that one).

  Switches:  -Port 8765   -Check (start, test, stop; no window)   -Shortcut (put a realX shortcut on the desktop)
  Nothing is installed, no setting is changed, no model is downloaded by this script.
#>
param(
  [int]$Port = 8765,
  [switch]$Check,
  [switch]$Shortcut,
  [switch]$Cloud,
  [switch]$App
)

$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

function Fail($msg) { Write-Host "ERROR: $msg" -ForegroundColor Red; if (-not $Check) { Read-Host 'Press Enter to close' | Out-Null }; exit 1 }

if ($Shortcut) {
  $cmd = Join-Path $here 'realX-app.cmd'
  $lnk = Join-Path ([Environment]::GetFolderPath('Desktop')) 'realX.lnk'
  $sh = New-Object -ComObject WScript.Shell
  $s = $sh.CreateShortcut($lnk)
  $s.TargetPath = $cmd
  $s.WorkingDirectory = $here
  $s.WindowStyle = 7                                  # minimised console; the studio has its own window
  $s.Description = 'realX photoreal studio (local, labelled virtual face)'
  $s.Save()
  Write-Host "Shortcut created: $lnk"
  exit 0
}

# 1. realx.exe
$candidates = @(
  $env:REALX_EXE,
  (Join-Path $here 'realx.exe'),
  (Join-Path $here '..\..\.venv\Scripts\realx.exe'),
  'D:\realx-venv\Scripts\realx.exe'
) | Where-Object { $_ }
$g = Get-Command realx -ErrorAction SilentlyContinue
if ($g) { $candidates += $g.Source }
function Test-Realx($path) {                      # a moved or half-deleted venv leaves a launcher that cannot start Python
  if (-not (Test-Path $path)) { return $false }
  try { & $path --help *> $null; return ($LASTEXITCODE -eq 0) } catch { return $false }
}
$exe = $candidates | Where-Object { Test-Realx $_ } | Select-Object -First 1
if (-not $exe) { Fail 'realx.exe was not found. Set REALX_EXE to its full path, or install realX in a virtual environment.' }
$exe = (Resolve-Path $exe).Path

# 2. port free?
$busy = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if ($busy) { Fail "Port $Port is already in use (is realX already running?). Close it, or run with -Port <other number>." }

# 3. server, hidden, fresh token
$bytes = New-Object byte[] 32
$rng = New-Object System.Security.Cryptography.RNGCryptoServiceProvider
$rng.GetBytes($bytes)
$token = [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+', '-').Replace('/', '_')
$env:REALX_TOKEN = $token
$log = Join-Path $env:TEMP 'realx-app'
$server = Start-Process -FilePath $exe -ArgumentList @('serve', '--port', $Port, '--no-browser') -WindowStyle Hidden -PassThru `
  -RedirectStandardOutput "$log.out.txt" -RedirectStandardError "$log.err.txt"
Remove-Item Env:\REALX_TOKEN

function Stop-Server { if ($server -and -not $server.HasExited) { & taskkill /PID $server.Id /T /F 2>&1 | Out-Null } }

# 4. wait until it answers
$ready = $false
$lastError = ''
for ($i = 0; $i -lt 60; $i++) {
  if ($server.HasExited) { $lastError = "the server process exited (code $($server.ExitCode))"; break }
  try {
    $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/api/safety" -Headers @{ Authorization = "Bearer $token" } -UseBasicParsing -TimeoutSec 2
    if ($r.StatusCode -eq 200) { $ready = $true; break }
    $lastError = "unexpected status $($r.StatusCode)"
  } catch { $lastError = $_.Exception.Message }
  Start-Sleep -Milliseconds 500
}
if (-not $ready) {
  $why = if (Test-Path "$log.err.txt") { (Get-Content "$log.err.txt" -Tail 5) -join "`n" } else { '' }
  Stop-Server
  Fail "The studio did not start ($lastError). Log: $log.err.txt`n$why"
}

if ($Check) { Write-Host "OK: studio answered on 127.0.0.1:$Port (server $($server.Id))"; Stop-Server; exit 0 }

# 5. app window
$route = if ($Cloud) { '/cloud' } elseif ($App) { '/app' } else { '/' }
$url = "http://127.0.0.1:$Port$route`?token=$token"
$edge = @("${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe", "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe") |
  Where-Object { Test-Path $_ } | Select-Object -First 1
try {
  if ($edge) {
    $profile = Join-Path $env:TEMP 'realx-app-profile'                  # own profile: the process lasts as long as the window
    Start-Process -FilePath $edge -Wait -ArgumentList @("--user-data-dir=$profile", "--app=$url", '--window-size=1360,900', '--no-first-run')
  } else {
    Start-Process $url
    Read-Host 'realX is running. Press Enter here to stop it' | Out-Null
  }
} finally {
  Stop-Server
}
