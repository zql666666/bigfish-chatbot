# fix_remote_restart.ps1
# Kill stray sshd, re-apply pubkey fixes to the SERVICE's real config, clean-restart.
# Run as Administrator in PowerShell:  .\fix_remote_restart.ps1
$ErrorActionPreference = 'Continue'

$PubKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINd9eDPOJqPQizndnHczk+dre6W9zGfDjL2s0G/SmLto bigfish-deploy@111.170.14.40"

Write-Host "=== 1) service bin path (detect custom -f config) ==="
$qc = sc qc sshd 2>&1 | Out-String
Write-Host $qc
$cfg = 'C:\ProgramData\ssh\sshd_config'
if ($qc -match '-f\s+"?([^"\r\n]+)"?') { $cfg = $Matches[1].Trim(); Write-Host ("CUSTOM_CONFIG=" + $cfg) }

$sshd = $null
foreach ($p in @('C:\Program Files\OpenSSH\OpenSSH-Win64\sshd.exe','C:\Program Files\OpenSSH\sshd.exe')) { if (Test-Path $p) { $sshd = $p; break } }
Write-Host ("SSHD_EXE=" + $sshd)

Write-Host ("=== 2) re-apply fixes to config: " + $cfg)
$text = [System.IO.File]::ReadAllText($cfg)
$lines = $text -split "`r?`n"
$out = @(); $i = 0
while ($i -lt $lines.Count) {
  $ln = $lines[$i]
  if ($ln -match '^\s*Match\s+Group\s+administrators\b') {
    $out += '# ' + $ln.TrimStart(); $i++
    while ($i -lt $lines.Count -and $lines[$i] -match '^\s+\S') { $out += '# ' + $lines[$i].TrimStart(); $i++ }
    continue
  }
  $out += $ln; $i++
}
$text = $out -join "`r`n"
$text = [regex]::Replace($text, '(?m)^[ \t]*AllowUsers\b.*$', '# $&')
$text = [regex]::Replace($text, '(?m)^[ \t]*DenyUsers\b.*$', '# $&')
$text = [regex]::Replace($text, '(?m)^[ \t]*DenyGroups\b.*$', '# $&')
function Set-Directive($t,$n,$v){ $pat="(?m)^[ \t#]*$n\b.*$"; if($t -match $pat){$t=[regex]::Replace($t,$pat,"$n $v")} else {$t=$t.TrimEnd()+"`r`n$n $v`r`n"}; return $t }
$text = Set-Directive $text 'PubkeyAuthentication' 'yes'
$text = Set-Directive $text 'PasswordAuthentication' 'yes'
$text = Set-Directive $text 'AuthorizedKeysFile' '.ssh/authorized_keys'
[System.IO.File]::WriteAllText($cfg, $text)
Write-Host "CONFIG_WRITTEN"

Write-Host "=== 3) write public key to BOTH files ==="
foreach ($f in @('C:\Users\Administrator\.ssh\authorized_keys','C:\ProgramData\ssh\administrators_authorized_keys')) {
  $d = Split-Path $f; if (-not (Test-Path $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
  [System.IO.File]::WriteAllText($f, $PubKey + "`r`n")
  Write-Host ("WROTE " + $f)
}

Write-Host "=== 4) fix permissions ==="
$sshDir = Split-Path $sshd
if (Test-Path (Join-Path $sshDir 'FixUserFilePermissions.ps1')) { & powershell -ExecutionPolicy Bypass -File (Join-Path $sshDir 'FixUserFilePermissions.ps1') | Out-Null; Write-Host "RAN FixUser" }
if (Test-Path (Join-Path $sshDir 'FixHostFilePermissions.ps1')) { & powershell -ExecutionPolicy Bypass -File (Join-Path $sshDir 'FixHostFilePermissions.ps1') | Out-Null; Write-Host "RAN FixHost" }

Write-Host "=== 5) HARD restart: kill all sshd, stop+start service ==="
taskkill /F /IM sshd.exe 2>$null
Start-Sleep 2
Stop-Service sshd -Force -ErrorAction SilentlyContinue
Start-Sleep 2
Start-Service sshd -ErrorAction SilentlyContinue
Start-Sleep 3
Write-Host ("sshd status: " + (Get-Service sshd).Status)

Write-Host "=== 6) who listens on 22 ==="
netstat -ano | findstr ":22 "
Write-Host "=== sshd pids ==="
Get-Process sshd -ErrorAction SilentlyContinue | ForEach-Object { Write-Host $_.Id }

Write-Host "=== 7) effective config ==="
& $sshd -T 2>&1 | Select-String -Pattern 'pubkeyauthentication|authorizedkeysfile'

Write-Host "RESTART_VERIFY_DONE"
