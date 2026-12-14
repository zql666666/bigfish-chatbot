# ===== bigfish remote access fix v2 =====
$ErrorActionPreference = 'Stop'

# 1) backup and rewrite sshd_config
$conf = "$env:ProgramData\ssh\sshd_config"
$bak = "$conf.bak_" + (Get-Date -Format 'yyyyMMddHHmmss')
Copy-Item $conf $bak

$lines = Get-Content -Path $conf
$out = New-Object System.Collections.ArrayList
$skip = $false
foreach ($l in $lines) {
    if ($skip) {
        if ($l -match '^\s*\S') { $skip = $false }
        else { [void]$out.Add('# ' + $l.TrimStart()); continue }
    }
    if ($l -match '^\s*Match\s+Group\s+administrators') {
        $skip = $true
        [void]$out.Add('# ' + $l.TrimStart())
        continue
    }
    if ($l -match '^\s*#?\s*PubkeyAuthentication') { continue }
    if ($l -match '^\s*#?\s*PasswordAuthentication') { continue }
    if ($l -match '^\s*#?\s*AuthorizedKeysFile') { continue }
    [void]$out.Add($l)
}
[void]$out.Add('')
[void]$out.Add('# === bigfish remote access ===')
[void]$out.Add('PubkeyAuthentication yes')
[void]$out.Add('PasswordAuthentication yes')
[void]$out.Add('AuthorizedKeysFile .ssh/authorized_keys')
Set-Content -Path $conf -Value $out -Encoding ASCII

# 2) write public key to standard location
$key = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINd9eDPOJqPQizndnHczk+dre6W9zGfDjL2s0G/SmLto bigfish-deploy@111.170.14.40'
$sshDir = "$env:USERPROFILE\.ssh"
if (-not (Test-Path $sshDir)) { New-Item -ItemType Directory -Path $sshDir -Force | Out-Null }
$ak = Join-Path $sshDir 'authorized_keys'
$exists = $false
if (Test-Path $ak) {
    try { if (Select-String -Path $ak -Pattern 'bigfish-deploy@111.170.14.40' -Quiet -ErrorAction SilentlyContinue) { $exists = $true } } catch {}
}
if (-not $exists) {
    Add-Content -Path $ak -Value $key -Encoding ASCII
    Write-Host "public key written: $ak"
} else {
    Write-Host "public key already exists, skip: $ak"
}

# 3) fix Windows strict file permissions via official script
$fix = Get-ChildItem 'C:\Program Files\OpenSSH' -Recurse -Filter 'FixUserFilePermissions.ps1' -ErrorAction SilentlyContinue | Select-Object -First 1
if ($fix) {
    Write-Host "fixing .ssh permissions ..."
    & powershell -ExecutionPolicy Bypass -File $fix.FullName
} else {
    Write-Host "FixUserFilePermissions.ps1 not found, skip"
}

# 4) restart sshd
Restart-Service sshd -Force
Start-Sleep -Seconds 2
$st = (Get-Service sshd).Status
Write-Host "sshd status: $st"
Write-Host "SSH_AUTH_FIXED"
