# fix_remote.ps1
# 修复已安装状态：补全 sshd_config + 重建正确的 ngrok 隧道配置 + 重启服务
# 用法（管理员 PowerShell，在 deploy 目录）： .\fix_remote.ps1
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch { [Net.ServicePointManager]::SecurityProtocol = 3072 }

$ErrorActionPreference = 'Stop'
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$ngrokExe = Join-Path $ScriptDir 'ngrok.exe'
$ngrokYml = Join-Path $ScriptDir 'ngrok_server.yml'
$nssmExe  = Join-Path $ScriptDir 'nssm.exe'

function Log($m){ Write-Host $m -ForegroundColor Cyan }
function Warn($m){ Write-Host $m -ForegroundColor Yellow }

# ---------- 1) 修复 sshd_config ----------
$sshDir = 'C:\ProgramData\ssh'
$sshdConfig = Join-Path $sshDir 'sshd_config'
if (-not (Test-Path $sshDir)) { New-Item -ItemType Directory -Path $sshDir -Force | Out-Null }

if (-not (Test-Path $sshdConfig)) {
    Log '未找到 sshd_config，创建默认配置 ...'
    $src = Get-ChildItem 'C:\Program Files\OpenSSH' -Recurse -Filter 'sshd_config' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($src -ne $null) {
        Copy-Item $src.FullName $sshdConfig -Force
        $cfg = [System.IO.File]::ReadAllText($sshdConfig)
    } else {
        $cfg = "Port 22`nListenAddress 0.0.0.0`nPasswordAuthentication yes`nPubkeyAuthentication yes`nAuthorizedKeysFile .ssh/authorized_keys`nSubsystem sftp sftp-server.exe`n"
        [System.IO.File]::WriteAllText($sshdConfig, $cfg, [System.Text.Encoding]::ASCII)
    }
}
# 确保端口 + 密码登录
$cfg = [System.IO.File]::ReadAllText($sshdConfig)
if ($cfg -notmatch '(?m)^#?\s*Port\s') { $cfg += "`nPort 22`n" } else { $cfg = [regex]::Replace($cfg,'(?m)^#?\s*Port\s+\d+','Port 22') }
if ($cfg -match '(?m)^#?\s*PasswordAuthentication\s+no') { $cfg = [regex]::Replace($cfg,'(?m)^#?\s*PasswordAuthentication\s+no','PasswordAuthentication yes') } elseif ($cfg -notmatch '(?m)^#?\s*PasswordAuthentication\s+yes') { $cfg += "`nPasswordAuthentication yes`n" }
[System.IO.File]::WriteAllText($sshdConfig, $cfg, [System.Text.Encoding]::ASCII)
Log 'sshd_config 已就绪（端口 22 + 密码登录）'

# 生成主机密钥
$keygen = Get-ChildItem 'C:\Program Files\OpenSSH' -Recurse -Filter 'ssh-keygen.exe' | Select-Object -First 1
if ($keygen -ne $null) {
    foreach ($t in @('rsa','ecdsa','ed25519')) {
        $p = Join-Path $sshDir ("ssh_host_" + $t + "_key")
        if (-not (Test-Path $p)) { Log ("生成主机密钥 " + $t); & $keygen.FullName -N '""' -t $t -f $p 2>$null }
    }
}
# 修复权限
$fixPerm = Get-ChildItem 'C:\Program Files\OpenSSH' -Recurse -Filter 'FixHostFilePermissions.ps1' | Select-Object -First 1
if ($fixPerm -ne $null) { & powershell -ExecutionPolicy Bypass -File $fixPerm.FullName }

# 重启 sshd
Log '重启 sshd 服务 ...'
Stop-Service sshd -Force -ErrorAction SilentlyContinue
Start-Sleep 2
Set-Service sshd -StartupType Automatic -ErrorAction SilentlyContinue
Start-Service sshd -ErrorAction SilentlyContinue
Start-Sleep 3
Log ("sshd 状态: " + (Get-Service sshd).Status)

# ---------- 2) 重建 ngrok_server.yml（去掉 tab 缩进 bug） ----------
$tok = ''
$srcYml = Join-Path $ScriptDir 'ngrok.yml'
if (Test-Path $srcYml) {
    $raw = [System.IO.File]::ReadAllText($srcYml, [System.Text.Encoding]::UTF8)
    $m = [regex]::Match($raw, 'authtoken:\s*(\S+)')
    if ($m.Success) { $tok = $m.Groups[1].Value.Trim('"') }
}
if (-not $tok -and (Test-Path $ngrokYml)) {
    $raw2 = [System.IO.File]::ReadAllText($ngrokYml, [System.Text.Encoding]::UTF8)
    $m2 = [regex]::Match($raw2, 'authtoken:\s*(\S+)')
    if ($m2.Success) { $tok = $m2.Groups[1].Value.Trim('"') }
}
if (-not $tok) { Warn '未找到 authtoken，请确认 deploy 目录有 ngrok.yml（含 token）'; $tok = 'REPLACE_WITH_YOUR_NGROK_AUTHTOKEN' }

# 注意：用空格缩进，绝不能用 tab
$ngrokCfg = "version: `"2`"`nauthtoken: $tok`ntunnels:`n  ssh:`n    proto: tcp`n    addr: 22`n"
[System.IO.File]::WriteAllText($ngrokYml, $ngrokCfg, [System.Text.Encoding]::UTF8)
Log 'ngrok_server.yml 已重建（修正缩进）'

# ---------- 3) 重启 ngrok 服务 ----------
if (Test-Path $nssmExe) {
    & $nssmExe stop ngrok 2>$null
    Start-Sleep 2
    & $nssmExe start ngrok
    Start-Sleep 4
    Log 'ngrok 服务已重启'
}

# ---------- 4) 自动获取公网地址 ----------
Start-Sleep 3
try {
    $r = Invoke-RestMethod -Uri 'http://127.0.0.1:4040/api/tunnels' -TimeoutSec 6
    foreach ($t in $r.tunnels) { Log ("==> 公网地址: " + $t.public_url) }
} catch {
    Warn '无法自动读取地址；请登录 ngrok.com -> Endpoints 查看，或在服务器运行： .\ngrok.exe start --all --config=.\ngrok_server.yml'
}

Log '===== 修复完成 ====='
