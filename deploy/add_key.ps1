# add_key.ps1
# 把部署公钥写入 Windows OpenSSH 实际读取的位置（administrator 属于 administrators 组，
# 默认 sshd_config 的 "Match Group administrators" 会强制它读
# C:\ProgramData\ssh\administrators_authorized_keys，而非用户目录下的 .ssh/authorized_keys）
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch { [Net.ServicePointManager]::SecurityProtocol = 3072 }

$ErrorActionPreference = 'Stop'

# 内嵌的真实部署公钥（与本地 id_ed25519_bigfish 私钥配对）
$key = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINd9eDPOJqPQizndnHczk+dre6W9zGfDjL2s0G/SmLto bigfish-deploy@111.170.14.40'

# 1) 用户目录下的 .ssh（兜底，部分配置会读这里）
$sshDir = Join-Path $env:USERPROFILE '.ssh'
$akUser = Join-Path $sshDir 'authorized_keys'
if (-not (Test-Path $sshDir)) { New-Item -ItemType Directory -Path $sshDir -Force | Out-Null }
if (-not (Test-Path $akUser)) { New-Item -ItemType File -Path $akUser -Force | Out-Null }
if (-not (Select-String -Path $akUser -Pattern 'bigfish-deploy@111.170.14.40' -Quiet -ErrorAction SilentlyContinue)) {
    Add-Content -Path $akUser -Value $key
    Write-Host ('公钥已写入(用户目录): ' + $akUser)
}

# 2) 关键：administrators 组实际读取的位置
$dataSsh = 'C:\ProgramData\ssh'
$akAdmin = Join-Path $dataSsh 'administrators_authorized_keys'
if (-not (Test-Path $dataSsh)) { New-Item -ItemType Directory -Path $dataSsh -Force | Out-Null }
if (-not (Test-Path $akAdmin)) { New-Item -ItemType File -Path $akAdmin -Force | Out-Null }
if (-not (Select-String -Path $akAdmin -Pattern 'bigfish-deploy@111.170.14.40' -Quiet -ErrorAction SilentlyContinue)) {
    Add-Content -Path $akAdmin -Value $key
    Write-Host ('公钥已写入(管理员位置): ' + $akAdmin)
}

# 3) 修复权限（Windows OpenSSH 对权限极其严格）
$fixUser = Get-ChildItem 'C:\Program Files\OpenSSH' -Recurse -Filter 'FixUserFilePermissions.ps1' -ErrorAction SilentlyContinue | Select-Object -First 1
if ($fixUser -ne $null) { & powershell -ExecutionPolicy Bypass -File $fixUser.FullName 2>$null }

$fixHost = Get-ChildItem 'C:\Program Files\OpenSSH' -Recurse -Filter 'FixHostFilePermissions.ps1' -ErrorAction SilentlyContinue | Select-Object -First 1
if ($fixHost -ne $null) { & powershell -ExecutionPolicy Bypass -File $fixHost.FullName 2>$null }

# 4) 重启 sshd 使配置/权限生效
Write-Host '重启 sshd 服务 ...'
Stop-Service sshd -Force -ErrorAction SilentlyContinue
Start-Sleep 2
Set-Service sshd -StartupType Automatic -ErrorAction SilentlyContinue
Start-Service sshd -ErrorAction SilentlyContinue
Start-Sleep 3
Write-Host ('sshd 状态: ' + (Get-Service sshd).Status)

Write-Host 'KEY_ADDED_OK'
