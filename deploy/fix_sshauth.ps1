# fix_sshauth.ps1
# 根治：Windows OpenSSH 未提供 publickey 认证的原因
#  - 显式开启 PubkeyAuthentication yes
#  - AuthorizedKeysFile 指向用户目录 .ssh/authorized_keys（已写好公钥）
#  - 注释掉 "Match Group administrators" 段（它会把 admin 的密钥指向管理员专用文件）
#  - 重启 sshd
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch { [Net.ServicePointManager]::SecurityProtocol = 3072 }
$ErrorActionPreference = 'Stop'

$cfgPath = 'C:\ProgramData\ssh\sshd_config'
$cfg = [System.IO.File]::ReadAllText($cfgPath)

# 1) PubkeyAuthentication yes
if ($cfg -match '(?m)^#?\s*PubkeyAuthentication\s+no') {
    $cfg = [regex]::Replace($cfg, '(?m)^#?\s*PubkeyAuthentication\s+no', 'PubkeyAuthentication yes')
} elseif ($cfg -notmatch '(?m)^#?\s*PubkeyAuthentication\s+yes') {
    $cfg += "`nPubkeyAuthentication yes`n"
}

# 2) AuthorizedKeysFile -> 用户目录
if ($cfg -match '(?m)^#?\s*AuthorizedKeysFile') {
    $cfg = [regex]::Replace($cfg, '(?m)^#?\s*AuthorizedKeysFile.*$', 'AuthorizedKeysFile .ssh/authorized_keys')
} else {
    $cfg += "`nAuthorizedKeysFile .ssh/authorized_keys`n"
}

# 3) 注释掉 Match Group administrators 段及其专用密钥路径
$cfg = [regex]::Replace($cfg, '(?m)^(\s*)Match Group administrators\s*$', '# $1Match Group administrators')
$cfg = [regex]::Replace($cfg, '(?m)^.*administrators_authorized_keys.*$', { param($m) '# ' + $m.Value })

# 4) 密码登录兜底开启
if ($cfg -match '(?m)^#?\s*PasswordAuthentication\s+no') {
    $cfg = [regex]::Replace($cfg, '(?m)^#?\s*PasswordAuthentication\s+no', 'PasswordAuthentication yes')
} elseif ($cfg -notmatch '(?m)^#?\s*PasswordAuthentication\s+yes') {
    $cfg += "`nPasswordAuthentication yes`n"
}

[System.IO.File]::WriteAllText($cfgPath, $cfg, [System.Text.Encoding]::UTF8)

# 5) 确保用户目录公钥存在 + 权限正确
$key = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINd9eDPOJqPQizndnHczk+dre6W9zGfDjL2s0G/SmLto bigfish-deploy@111.170.14.40'
$sshDir = Join-Path $env:USERPROFILE '.ssh'
$ak = Join-Path $sshDir 'authorized_keys'
if (-not (Test-Path $sshDir)) { New-Item -ItemType Directory -Path $sshDir -Force | Out-Null }
if (-not (Test-Path $ak)) { New-Item -ItemType File -Path $ak -Force | Out-Null }
if (-not (Select-String -Path $ak -Pattern 'bigfish-deploy@111.170.14.40' -Quiet -ErrorAction SilentlyContinue)) {
    Add-Content -Path $ak -Value $key
}
$fixUser = Get-ChildItem 'C:\Program Files\OpenSSH' -Recurse -Filter 'FixUserFilePermissions.ps1' -ErrorAction SilentlyContinue | Select-Object -First 1
if ($fixUser -ne $null) { & powershell -ExecutionPolicy Bypass -File $fixUser.FullName 2>$null }

# 6) 重启 sshd
Write-Host '重启 sshd 服务 ...'
Stop-Service sshd -Force -ErrorAction SilentlyContinue
Start-Sleep 2
Set-Service sshd -StartupType Automatic -ErrorAction SilentlyContinue
Start-Service sshd -ErrorAction SilentlyContinue
Start-Sleep 3
Write-Host ('sshd 状态: ' + (Get-Service sshd).Status)

# 7) 打印关键配置供核对
Write-Host '---- sshd_config 关键行 ----'
Select-String -Path $cfgPath -Pattern 'PubkeyAuthentication|AuthorizedKeysFile|PasswordAuthentication|Match Group' | ForEach-Object { Write-Host $_.Line }

Write-Host 'SSH_AUTH_FIXED'
