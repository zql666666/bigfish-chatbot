# fix_remote_v2.ps1
# Full reset of OpenSSH server auth on Windows Server 2012 R2.
# - dumps BEFORE state (incl. effective config for THIS user via -C)
# - writes a BRAND NEW sshd_config with no Match blocks
# - writes pubkey to both possible locations + icacls permissions
# - hard restarts sshd, verifies who listens on :22
# - runs a LOCAL loopback pubkey self-test on the server itself
# - dumps OpenSSH event log
# - writes everything to Desktop\bigfish_report.txt AND to the clipboard
#
# Run in an ADMINISTRATOR PowerShell:  .\fix_remote_v2.ps1

$ErrorActionPreference = 'Continue'
$PubKey  = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINd9eDPOJqPQizndnHczk+dre6W9zGfDjL2s0G/SmLto bigfish-deploy@111.170.14.40'
$OpenSsh = 'C:\Program Files\OpenSSH\OpenSSH-Win64'
$sshdExe = Join-Path $OpenSsh 'sshd.exe'
$sshExe  = Join-Path $OpenSsh 'ssh.exe'
$kgExe   = Join-Path $OpenSsh 'ssh-keygen.exe'
$cfg     = 'C:\ProgramData\ssh\sshd_config'
$AdmKeys = 'C:\Users\Administrator\.ssh\authorized_keys'
$ProgKeys= 'C:\ProgramData\ssh\administrators_authorized_keys'
$Report  = 'C:\Users\Administrator\Desktop\bigfish_report.txt'

New-Item -ItemType Directory -Path (Split-Path $Report) -Force | Out-Null
Set-Content -Path $Report -Value ('=== BIGFISH SSH RESET REPORT  ' + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ===')

function W($s) {
    $line = [string]$s
    Add-Content -Path $Report -Value $line
    Write-Host $line
}

W ''
W '##### 1) BEFORE #####'
$svc = Get-WMIObject Win32_Service -Filter "Name='sshd'" -ErrorAction SilentlyContinue
if ($svc) {
    W ('SERVICE PathName : ' + $svc.PathName)
    W ('SERVICE State    : ' + $svc.State + '   StartMode: ' + $svc.StartMode)
} else { W 'SERVICE sshd NOT FOUND' }
W ('sshd.exe exists  : ' + (Test-Path $sshdExe))
if (Test-Path $sshdExe) {
    $ver = (Get-Item $sshdExe).VersionInfo.FileVersion
    W ('sshd.exe version: ' + $ver)
}
Get-Process sshd -ErrorAction SilentlyContinue | ForEach-Object {
    W ('PROC pid=' + $_.Id + '  start=' + $_.StartTime + '  path=' + $_.Path)
}
if (Test-Path $cfg) {
    W ('CONFIG path      : ' + $cfg)
    W ('CONFIG LastWrite : ' + (Get-Item $cfg).LastWriteTime)
    W ('CONFIG size      : ' + (Get-Item $cfg).Length)
} else { W 'CONFIG MISSING at ' + $cfg }
W ''
W '--- 1a) sshd -T  GLOBAL  (auth-related lines) ---'
if (Test-Path $sshdExe) {
    (& $sshdExe -T 2>&1) | ForEach-Object {
        if ("$_" -match 'pubkey|authorizedkeys|authenticationmethods|passwordauth|strictmodes|usepam|permitempty') { W ("GLOBAL| " + $_) }
    }
}
W ''
W '--- 1b) sshd -T -C user=administrator,host=localhost,addr=127.0.0.1  (EFFECTIVE FOR OUR USER) ---'
if (Test-Path $sshdExe) {
    (& $sshdExe -T -C user=administrator,host=localhost,addr=127.0.0.1 2>&1) | ForEach-Object {
        if ("$_" -match 'pubkey|authorizedkeys|authenticationmethods|passwordauth|strictmodes') { W ("USRCTX| " + $_) }
    }
}
W ''
W '--- 1c) any other sshd_config copies on disk ---'
foreach ($p in @('C:\ProgramData\ssh\sshd_config','C:\Program Files\OpenSSH\sshd_config','C:\Program Files\OpenSSH\OpenSSH-Win64\sshd_config')) {
    if (Test-Path $p) { W ('  exists: ' + $p + '   lastwrite=' + (Get-Item $p).LastWriteTime) }
}
W ''
W '--- 1d) authorized_keys files present ---'
foreach ($p in @($AdmKeys, $ProgKeys)) {
    if (Test-Path $p) {
        $lines = @(Get-Content $p -ErrorAction SilentlyContinue | Where-Object { $_.Trim() -ne '' })
        W ('  ' + $p + '  lines=' + $lines.Count + '  len0=' + $(if ($lines.Count -gt 0) { $lines[0].Length } else { 0 }))
        if ($lines.Count -gt 0) { W ('     content: ' + $lines[0]) }
    } else { W ('  MISSING: ' + $p) }
}

W ''
W '##### 2) BACKUP + BRAND NEW sshd_config (no Match blocks) #####'
if (Test-Path $cfg) {
    $bak = 'C:\ProgramData\ssh\sshd_config.bak_' + (Get-Date -Format 'yyyyMMdd_HHmmss')
    Copy-Item $cfg $bak -Force
    W ('BACKUP -> ' + $bak)
}
$newCfg = @'
Port 22
AddressFamily any
ListenAddress 0.0.0.0
ListenAddress ::
HostKey C:/ProgramData/ssh/ssh_host_rsa_key
HostKey C:/ProgramData/ssh/ssh_host_ecdsa_key
HostKey C:/ProgramData/ssh/ssh_host_ed25519_key
HostKey C:/ProgramData/ssh/ssh_host_mldsa44_ed25519_key
PubkeyAuthentication yes
PasswordAuthentication yes
PermitRootLogin yes
AuthorizedKeysFile .ssh/authorized_keys
AuthorizedKeysFile C:/ProgramData/ssh/administrators_authorized_keys
StrictModes no
UsePAM no
PermitEmptyPasswords no
PrintMotd no
X11Forwarding no
LoginGraceTime 120
Subsystem sftp sftp-server.exe
'@
$newCfg = ($newCfg -replace "`r?`n", "`r`n")
[System.IO.File]::WriteAllText($cfg, $newCfg)
W ('NEW CONFIG WRITTEN (' + $newCfg.Length + ' bytes) to ' + $cfg)
W '--- verify sshd accepts it ---'
(& $sshdExe -t -f $cfg 2>&1) | ForEach-Object { W ('  cfgtest| ' + $_) }
W ('  cfgtest exit=' + $LASTEXITCODE)

W ''
W '##### 3) WRITE PUBKEY TO BOTH FILES + FIX ACL #####'
foreach ($d in @('C:\Users\Administrator\.ssh','C:\ProgramData\ssh')) {
    if (-not (Test-Path $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
}
[System.IO.File]::WriteAllText($AdmKeys,  ($PubKey + "`r`n"))
[System.IO.File]::WriteAllText($ProgKeys, ($PubKey + "`r`n"))
W ('WROTE ' + $AdmKeys)
W ('WROTE ' + $ProgKeys)
foreach ($p in @($AdmKeys, $ProgKeys, 'C:\Users\Administrator\.ssh', 'C:\ProgramData\ssh')) {
    (& icacls.exe $p /inheritance:r /grant '*S-1-5-32-544:F' /grant '*S-1-5-18:F' 2>&1) | ForEach-Object { W ('  icacls ' + $p + ' | ' + $_) }
}
foreach ($sd in @('C:\Program Files\OpenSSH\OpenSSH-Win64','C:\Program Files\OpenSSH')) {
    $fixu = Join-Path $sd 'FixUserFilePermissions.ps1'
    if (Test-Path $fixu) { (& powershell.exe -ExecutionPolicy Bypass -File $fixu 2>&1) | ForEach-Object { W ('  FixUserFilePermissions | ' + $_) } }
}

W ''
W '##### 4) HARD RESTART SSHD #####'
(& taskkill.exe /F /IM sshd.exe 2>&1) | ForEach-Object { W ('  taskkill | ' + $_) }
Start-Sleep -Seconds 3
Stop-Service sshd -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 2
Start-Service sshd -ErrorAction SilentlyContinue
Start-Sleep -Seconds 4
$ss = Get-Service sshd -ErrorAction SilentlyContinue
W ('SERVICE state now: ' + $(if ($ss) { $ss.Status } else { 'MISSING' }))
Get-Process sshd -ErrorAction SilentlyContinue | ForEach-Object {
    W ('PROC pid=' + $_.Id + '  start=' + $_.StartTime + '  path=' + $_.Path)
}
W '--- who listens on 22 ---'
(& netstat.exe -ano 2>&1) | ForEach-Object { if ("$_" -match ':22\s') { W ('  netstat | ' + $_) } }
W '--- effective config for administrator AFTER fix ---'
(& $sshdExe -T -C user=administrator,host=localhost,addr=127.0.0.1 2>&1) | ForEach-Object {
    if ("$_" -match 'pubkey|authorizedkeys|authenticationmethods|passwordauth') { W ('  AFTER| ' + $_) }
}

W ''
W '##### 5) LOCAL LOOPBACK SELF TEST (server tests itself) #####'
$testKey = 'C:\Users\Administrator\bigfish_test_key'
if (Test-Path $testKey) { Remove-Item $testKey -Force -ErrorAction SilentlyContinue }
if (Test-Path $kgExe) {
    W ('generating temp key: ' + $testKey)
    $kgCmd = '"' + $kgExe + '" -t ed25519 -f C:\Users\Administrator\bigfish_test_key -N "" -q'
    (& cmd.exe /c $kgCmd 2>&1) | ForEach-Object { W ('  keygen | ' + $_) }
} else { W 'ssh-keygen.exe NOT FOUND - skipping local test' }
if ((Test-Path $testKey) -and (Test-Path $sshExe)) {
    W '--- ssh -v to 127.0.0.1 ---'
    (& $sshExe -v -o StrictHostKeyChecking=no -o UserKnownHostsFile=NUL -o BatchMode=yes -o ConnectTimeout=10 -i C:\Users\Administrator\bigfish_test_key administrator@127.0.0.1 "echo LOOPBACK_AUTH_OK" 2>&1) | ForEach-Object { W ('  ssh | ' + $_) }
} else { W 'LOOPBACK TEST SKIPPED' }

W ''
W '##### 6) OPENSSH EVENT LOG (last 30) #####'
foreach ($ln in @('OpenSSH/Operational','OpenSSH')) {
    try {
        $ev = Get-WinEvent -LogName $ln -MaxEvents 30 -ErrorAction Stop
        W ('--- log: ' + $ln + ' (' + @($ev).Count + ' entries) ---')
        $ev | ForEach-Object { W ('  ' + $_.TimeCreated + '  ' + $_.LevelDisplayName + '  ' + ($_.Message -replace "`r`n", ' / ')) }
    } catch { W ('--- log ' + $ln + ' unavailable: ' + $_.Exception.Message) }
}

W ''
W '##### 7) FINAL SUMMARY #####'
$ok = (Test-Path $AdmKeys) -and ((Get-Content $AdmKeys -ErrorAction SilentlyContinue | Where-Object { $_.Trim() -ne '' }).Count -ge 1)
W ('pubkey file has content : ' + $ok)
W ('sshd service state      : ' + (Get-Service sshd).Status)
W ('report file             : ' + $Report)
W ''
W '===== BIGFISH_SSH_RESET_DONE ====='

try {
    $txt = Get-Content $Report -Raw -ErrorAction Stop
    $txt | & clip.exe
    W 'report copied to CLIPBOARD (paste it into the chat)'
} catch { W ('clipboard copy failed: ' + $_.Exception.Message) }
