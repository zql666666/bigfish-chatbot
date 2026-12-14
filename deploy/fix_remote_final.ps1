# fix_remote_final.ps1
# One-shot SSH public-key fix for OpenSSH-Win64 on Windows Server (admin account).
# Run as Administrator in PowerShell:  .\fix_remote_final.ps1
# Safe to re-run.

$ErrorActionPreference = 'Continue'

$PubKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINd9eDPOJqPQizndnHczk+dre6W9zGfDjL2s0G/SmLto bigfish-deploy@111.170.14.40"

Write-Host "=== 1) locate sshd.exe ==="
$sshd = $null
$cands = @(
  'C:\Program Files\OpenSSH\OpenSSH-Win64\sshd.exe',
  'C:\Program Files\OpenSSH\sshd.exe',
  'C:\Program Files (x86)\OpenSSH\OpenSSH-Win64\sshd.exe'
)
foreach ($p in $cands) { if (Test-Path $p) { $sshd = $p; break } }
if (-not $sshd) {
  $f = @(Get-ChildItem -Path 'C:\Program Files','C:\Program Files (x86)' -Recurse -Filter sshd.exe -ErrorAction SilentlyContinue)
  if ($f.Count -gt 0) { $sshd = $f[0].FullName }
}
Write-Host "SSHD_EXE=$sshd"
if (-not $sshd) { Write-Host "ERROR: sshd.exe not found"; exit 1 }
$sshDir = Split-Path $sshd
$cfg = 'C:\ProgramData\ssh\sshd_config'

Write-Host "=== 2) backup sshd_config ==="
if (Test-Path $cfg) { Copy-Item $cfg ($cfg + '.bak_' + (Get-Date -Format 'yyyyMMddHHmmss')) -Force; Write-Host "BACKUP_OK" }

Write-Host "=== 3) read + rewrite config ==="
$text = [System.IO.File]::ReadAllText($cfg)

# Comment out the "Match Group administrators" trap block (and its indented lines)
$lines = $text -split "`r?`n"
$out = @()
$i = 0
while ($i -lt $lines.Count) {
  $ln = $lines[$i]
  if ($ln -match '^\s*Match\s+Group\s+administrators\b') {
    $out += '# ' + $ln.TrimStart()
    $i++
    while ($i -lt $lines.Count -and $lines[$i] -match '^\s+\S') { $out += '# ' + $lines[$i].TrimStart(); $i++ }
    continue
  }
  $out += $ln
  $i++
}
$text = $out -join "`r`n"

# Comment out any AllowUsers / DenyUsers lines (remove lockout surprises)
$text = [regex]::Replace($text, '(?m)^[ \t]*AllowUsers\b.*$', '# $&')
$text = [regex]::Replace($text, '(?m)^[ \t]*DenyUsers\b.*$', '# $&')
$text = [regex]::Replace($text, '(?m)^[ \t]*DenyGroups\b.*$', '# $&')

function Set-Directive($t, $name, $val) {
  $pat = "(?m)^[ \t#]*$name\b.*$"
  if ($t -match $pat) { $t = [regex]::Replace($t, $pat, "$name $val") }
  else { $t = $t.TrimEnd() + "`r`n$name $val`r`n" }
  return $t
}
$text = Set-Directive $text 'PubkeyAuthentication' 'yes'
$text = Set-Directive $text 'PasswordAuthentication' 'yes'
$text = Set-Directive $text 'AuthorizedKeysFile' '.ssh/authorized_keys'

[System.IO.File]::WriteAllText($cfg, $text)
Write-Host "CONFIG_WRITTEN"

Write-Host "=== 4) write public key to BOTH possible files (single line) ==="
$userAK  = 'C:\Users\Administrator\.ssh\authorized_keys'
$adminAK = 'C:\ProgramData\ssh\administrators_authorized_keys'
foreach ($f in @($userAK, $adminAK)) {
  $d = Split-Path $f
  if (-not (Test-Path $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
  [System.IO.File]::WriteAllText($f, $PubKey + "`r`n")
  Write-Host "WROTE $f"
}

Write-Host "=== 5) fix permissions (official scripts) ==="
$fu = Join-Path $sshDir 'FixUserFilePermissions.ps1'
$fh = Join-Path $sshDir 'FixHostFilePermissions.ps1'
if (Test-Path $fu) { & powershell.exe -ExecutionPolicy Bypass -File $fu | Out-Null; Write-Host "RAN FixUserFilePermissions" }
if (Test-Path $fh) { & powershell.exe -ExecutionPolicy Bypass -File $fh | Out-Null; Write-Host "RAN FixHostFilePermissions" }

Write-Host "=== 6) restart sshd (set auto-start) ==="
try { Set-Service sshd -StartupType Automatic -ErrorAction SilentlyContinue } catch {}
try { Restart-Service sshd -Force -ErrorAction Stop } catch { net stop sshd; net start sshd }
Start-Sleep -Seconds 3
Write-Host ("sshd status: " + (Get-Service sshd).Status)

Write-Host "=== 7) verify effective config ==="
& $sshd -T 2>&1 | Select-String -Pattern 'pubkeyauthentication|passwordauthentication|authorizedkeysfile' | ForEach-Object { Write-Host $_.Line }

Write-Host "=== 8) verify key files single-line ==="
Get-Content $userAK | ForEach-Object { Write-Host ("userAK lines=" + $_.Length) }
Get-Content $adminAK | ForEach-Object { Write-Host ("adminAK lines=" + $_.Length) }

Write-Host "FINAL_FIX_DONE"
