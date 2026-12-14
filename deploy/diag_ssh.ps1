# ===== diag_ssh.ps1 : 诊断并彻底修复 sshd 公钥登录 =====
$conf = "$env:ProgramData\ssh\sshd_config"
$sshd = "C:\Program Files\OpenSSH\sshd.exe"

Write-Host "=== 1) sshd_config 关键行 ==="
Get-Content $conf | Select-String -Pattern 'PubkeyAuthentication|PasswordAuthentication|AuthorizedKeysFile|Match Group' | ForEach-Object { $_.Line }

Write-Host "=== 2) sshd -T 生效配置(pubkey/auth) ==="
if (Test-Path $sshd) {
    & $sshd -T 2>&1 | Select-String -Pattern 'pubkeyauthentication|passwordauthentication|authorizedkeysfile'
} else {
    Write-Host "未找到 sshd.exe"
}

Write-Host "=== 3) 22 端口监听 ==="
try {
    Get-NetTCPConnection -LocalPort 22 -ErrorAction SilentlyContinue | ForEach-Object { "LISTEN $($_.LocalAddress):$($_.LocalPort) state=$($_.State)" }
} catch { Write-Host "Get-NetTCPConnection 失败" }

Write-Host "=== 4) authorized_keys 内容 ==="
$ak = "$env:USERPROFILE\.ssh\authorized_keys"
if (Test-Path $ak) { Get-Content $ak } else { Write-Host "authorized_keys 不存在" }

Write-Host "=== 5) 彻底重启 sshd ==="
Stop-Service sshd -Force -ErrorAction SilentlyContinue
Start-Sleep 2
Start-Service sshd -ErrorAction SilentlyContinue
Start-Sleep 2
Write-Host ("sshd status: " + (Get-Service sshd).Status)

Write-Host "=== 6) 重启后 sshd -T pubkey ==="
if (Test-Path $sshd) { & $sshd -T 2>&1 | Select-String -Pattern 'pubkeyauthentication' }

Write-Host "DIAG_DONE"
