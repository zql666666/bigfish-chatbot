# diag3.ps1 - get real service PathName (WMI), full config, and sshd log file
$ErrorActionPreference = 'Continue'

Write-Host "=== A) service PathName via WMI ==="
$svc = Get-WmiObject Win32_Service -ErrorAction SilentlyContinue | Where-Object { $_.Name -eq 'sshd' -or $_.DisplayName -like '*SSH*' }
if ($svc) {
  $svc | ForEach-Object { Write-Host ("Name=" + $_.Name + " Display=" + $_.DisplayName + " State=" + $_.State + " StartMode=" + $_.StartMode); Write-Host ("PathName=" + $_.PathName) }
} else {
  Write-Host "NO sshd service found via WMI"
}

Write-Host "=== B) full sshd_config ==="
$cfg = 'C:\ProgramData\ssh\sshd_config'
if (Test-Path $cfg) { Get-Content $cfg | ForEach-Object { Write-Host $_ } } else { Write-Host "cfg not found" }

Write-Host "=== C) effective config (all auth/match/allow/deny lines) ==="
$bin = 'C:\Program Files\OpenSSH\OpenSSH-Win64\sshd.exe'
if (Test-Path $bin) {
  & $bin -T 2>&1 | Select-String -Pattern 'pubkey|authorizedkeys|password|match|allow|deny|authenticationmethods|hostkey'
} else { Write-Host "bin not found" }

Write-Host "=== D) sshd log files ==="
$logDir = 'C:\ProgramData\ssh\logs'
if (Test-Path $logDir) {
  Get-ChildItem $logDir | ForEach-Object { Write-Host ("LOG " + $_.FullName + " " + $_.Length) }
  $lf = Get-ChildItem $logDir -Filter *.log | Sort-Object LastWriteTime -Descending | Select-Object -First 1
  if ($lf) { Write-Host "--- tail of $($lf.FullName) ---"; Get-Content $lf.FullName -Tail 30 | ForEach-Object { Write-Host $_ } }
} else {
  Write-Host "no logs dir; checking SyslogFacility in config above"
}

Write-Host "=== E) host keys present ==="
Get-ChildItem 'C:\ProgramData\ssh' -ErrorAction SilentlyContinue | Where-Object { $_.Name -like 'ssh_host_*' } | ForEach-Object { Write-Host $_.Name }

Write-Host "DIAG3_DONE"
