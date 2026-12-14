# diag2.ps1 - decisive SSH diagnosis: service bin, running proc, effective config, sshd event log
$ErrorActionPreference = 'Continue'

Write-Host "=== A) sc qc sshd (full) ==="
$qc = sc qc sshd 2>&1 | Out-String
Write-Host $qc

$bin = $null
$cfg = 'C:\ProgramData\ssh\sshd_config'
if ($qc -match 'BINARY_PATH_NAME\s*:\s*"?([^"\r\n]+)"?') {
  $bline = $Matches[1].Trim()
  Write-Host ("BINLINE=" + $bline)
  $tokens = $bline -split '\s+'
  $bin = $tokens[0].Trim('"')
  if ($bline -match '-f\s+"?([^"\r\n]+)"?') { $cfg = $Matches[1].Trim() }
}
Write-Host ("SERVICE_BIN=" + $bin)
Write-Host ("SERVICE_CFG=" + $cfg)

Write-Host "=== B) running sshd processes (path) ==="
Get-Process sshd -ErrorAction SilentlyContinue | ForEach-Object { Write-Host ("PID=" + $_.Id + " PATH=" + $_.Path) }

Write-Host "=== C) effective config from SERVICE bin/cfg ==="
if ($bin -and (Test-Path $bin)) {
  $a = @('-T')
  if ($cfg -ne 'C:\ProgramData\ssh\sshd_config') { $a += '-f'; $a += $cfg }
  & $bin @a 2>&1 | Select-String -Pattern 'pubkey|authorizedkeysfile|passwordauth|match'
} else {
  Write-Host "SERVICE_BIN not found / not resolvable"
}

Write-Host "=== D) authorized_keys line lengths ==="
if (Test-Path 'C:\Users\Administrator\.ssh\authorized_keys') { (Get-Content 'C:\Users\Administrator\.ssh\authorized_keys') | ForEach-Object { Write-Host ("userAK len=" + $_.Length) } }
if (Test-Path 'C:\ProgramData\ssh\administrators_authorized_keys') { (Get-Content 'C:\ProgramData\ssh\administrators_authorized_keys') | ForEach-Object { Write-Host ("adminAK len=" + $_.Length) } }

Write-Host "=== E) sshd event log (recent 20) ==="
Get-EventLog -LogName Application -Source sshd -Newest 20 -ErrorAction SilentlyContinue | ForEach-Object { Write-Host ($_.TimeGenerated.ToString('yyyy-MM-dd HH:mm:ss') + " [" + $_.EntryType + "] " + $_.Message) }

Write-Host "DIAG2_DONE"
