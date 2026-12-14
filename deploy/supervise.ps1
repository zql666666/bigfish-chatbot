# supervise.ps1 - keep BigFatFish alive (auto-restart on crash / exit)
#
# This is the Windows guardian engine. start_bigfish.bat launches it.
# Features:
#   * Auto-restart on crash or unexpected exit
#   * Daily log file under logs/guard_YYYY-MM-DD.log (console output mirrored live)
#   * Crash-storm backoff: if it dies within FastCrashWindow seconds, the retry
#     delay doubles (1 -> 2 -> 4 ... capped at 300s) so a broken config can't
#     spam restarts. A clean run resets the backoff.
#   * Give-up limit: after MaxRestarts consecutive crashes it stops and asks for
#     human intervention instead of looping forever.
#   * Graceful stop: create data/guard.stop (or run stop_bigfish.bat) to stop the
#     guardian and its child python process.
#   * Writes its own PID to data/guard.pid so stop_bigfish.bat can kill the tree.
#
# Usage (normally invoked by start_bigfish.bat, not by hand):
#   powershell -ExecutionPolicy Bypass -File supervise.ps1 -WorkDir "E:\大肥鱼"

param(
  [string]$Python,
  [string]$Script = "main.py",
  [string]$WorkDir,
  [int]$MaxRestarts = 50,        # give up after this many consecutive crashes
  [int]$FastCrashWindow = 10,    # exit within this many seconds = "fast crash"
  [int]$MaxBackoff = 300,        # cap retry delay at 5 minutes
  [string]$LogDir,
  [string]$StopFile,
  [string]$PidFile
)

$ErrorActionPreference = 'Continue'

# Force UTF-8 so python's emoji / Chinese logs don't crash under GBK codepage.
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

# ---- resolve paths ----
if (-not $WorkDir) { $WorkDir = Split-Path -Parent $MyInvocation.MyCommand.Path }
if (-not $LogDir)  { $LogDir  = Join-Path $WorkDir 'logs' }
if (-not $StopFile){ $StopFile= Join-Path $WorkDir 'data\guard.stop' }
if (-not $PidFile) { $PidFile = Join-Path $WorkDir 'data\guard.pid' }

# Pick a python interpreter: explicit arg > D:\python.exe > venv > PATH python
$candidates = @('D:\python.exe', (Join-Path $WorkDir 'venv\Scripts\python.exe'), 'python')
if (-not $Python) {
  foreach ($c in $candidates[0..1]) {
    if (Test-Path $c) { $Python = $c; break }
  }
  if (-not $Python) { $Python = 'python' }
}
if ($Python -ne 'python' -and -not (Test-Path $Python)) {
  Write-Error ("python not found: " + $Python)
  exit 1
}

New-Item -ItemType Directory -Force -Path $LogDir                 | Out-Null
New-Item -ItemType Directory -Force -Path (Split-Path $PidFile -Parent) | Out-Null
# Record this guardian PID (ascii, easy for stop_bigfish.bat to parse)
$PID | Out-File -FilePath $PidFile -Encoding ascii

function Stamp { Get-Date -Format 'yyyy-MM-dd HH:mm:ss' }
function DayLog { Join-Path $LogDir ("guard_" + (Get-Date -Format 'yyyy-MM-dd') + ".log") }

$backoff  = 1
$restarts = 0
$lastExit = $null

Write-Host ("[supervise] guardian started  python=" + $Python + "  script=" + $Script)
Write-Host ("[supervise] logs -> " + $LogDir + "   stop flag -> " + $StopFile)

while ($true) {
  # Honor a stop request before (re)launching.
  if (Test-Path $StopFile) {
    Add-Content -Path (DayLog) -Value ((Stamp) + " [supervise] stop flag present, exiting.")
    Write-Host ("[supervise] stop flag present, guardian exiting.")
    break
  }

  $log = DayLog
  $restarts++
  Add-Content -Path $log -Value ((Stamp) + " [supervise] === launching BigFatFish (attempt $restarts) ===")
  Write-Host ((Stamp) + " [supervise] launching BigFatFish (attempt $restarts)...")

  try {
    # Run in the foreground so Ctrl+C kills the whole tree; Tee mirrors output
    # to both the console and the daily log file (Append keeps history).
    & $Python -u $Script 2>&1 | Tee-Object -FilePath $log -Append
  } catch {
    Add-Content -Path $log -Value ((Stamp) + " [supervise] launch error: " + $_.Exception.Message)
    Write-Host ("[supervise] launch error: " + $_.Exception.Message)
  }

  # Child exited. If a stop was requested, do not restart.
  if (Test-Path $StopFile) {
    Add-Content -Path $log -Value ((Stamp) + " [supervise] stop flag present after exit, guardian exiting.")
    Write-Host ("[supervise] stop flag present, guardian exiting.")
    break
  }

  # Compute retry delay with crash-storm backoff.
  $interval = if ($lastExit) { [int]((Get-Date) - $lastExit).TotalSeconds } else { 999 }
  $lastExit = Get-Date
  if ($interval -lt $FastCrashWindow) {
    $delay = [Math]::Min($backoff, $MaxBackoff)
    $backoff = [Math]::Min($backoff * 2, $MaxBackoff)
    $why = "fast crash (${interval}s), backing off"
  } else {
    $delay = 3
    $backoff = 1
    $why = "clean-ish exit, short delay"
  }

  if ($restarts -ge $MaxRestarts) {
    Add-Content -Path $log -Value ((Stamp) + " [supervise] $restarts consecutive crashes, giving up. Check logs.")
    Write-Host ("[supervise] $restarts consecutive crashes -> giving up. Please check logs\ manually.")
    break
  }

  Add-Content -Path $log -Value ((Stamp) + " [supervise] exited; $why; restart in ${delay}s (attempt $($restarts+1)).")
  Write-Host ((Stamp) + " [supervise] exited; $why; restart in ${delay}s...")

  # Sleep in 1s steps so a stop request is honored during the backoff window.
  $elapsed = 0
  while ($elapsed -lt $delay) {
    if (Test-Path $StopFile) {
      Write-Host ("[supervise] stop flag present during backoff, guardian exiting.")
      break
    }
    Start-Sleep -Seconds 1
    $elapsed++
  }
  if (Test-Path $StopFile) { break }
}
