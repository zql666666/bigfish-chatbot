# setup_remote.ps1
# ============================================================
# 在云服务器上【一次性】运行：确认/安装 OpenSSH + 用 ngrok 把 SSH(22) 反穿透到公网。
# 运行后，机器人所在的云服务器就有一个可被 ssh/scp 访问的公网入口，
# 之后在本机(WorkBuddy 环境)就能直接把改动 scp 推上去，无需再手动搬文件。
#
# 本脚本依赖文件（已随补丁包一起放在同目录，无需联网下载）：
#   ngrok.exe          - ngrok 客户端
#   ngrok.yml          - 含你的 authtoken（脚本会自动提取并生成 ssh 隧道配置）
#   OpenSSH-Win64.zip  - OpenSSH for Windows（缺 OpenSSH 时直接用，不联网）
#   nssm.zip           - nssm 服务封装工具（注册 ngrok 为服务时用，不联网）
#
# 用法（管理员 PowerShell，在 deploy 目录）：
#   .\setup_remote.ps1
# ============================================================
# 老系统 TLS 兼容：强制 TLS1.2，否则 https 下载会 "未能创建 SSL/TLS 安全通道"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.IO.Compression.FileSystem

function Log($m){ Write-Host $m -ForegroundColor Cyan }
function Warn($m){ Write-Host $m -ForegroundColor Yellow }
function Die($m){ Write-Host ("ERROR: " + $m) -ForegroundColor Red; exit 1 }

$ScriptDir  = Split-Path -Parent $MyInvocation.MyCommand.Definition
$ngrokExe   = Join-Path $ScriptDir 'ngrok.exe'
$ngrokYml   = Join-Path $ScriptDir 'ngrok_server.yml'
$nssmZip    = Join-Path $ScriptDir 'nssm.zip'
$nssmExe    = Join-Path $ScriptDir 'nssm.exe'
$openSshZip = Join-Path $ScriptDir 'OpenSSH-Win64.zip'
$openSshDir = 'C:\Program Files\OpenSSH'
$SshPort    = 22

# 0) 管理员检查
$id = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object System.Security.Principal.WindowsPrincipal($id)
if (-not $principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Die '请用【管理员】身份打开 PowerShell 再运行（右键 -> 以管理员身份运行）'
}

# 1) ngrok.exe 检查
if (-not (Test-Path $ngrokExe)) { Die "未找到 ngrok.exe（补丁包应包含），路径：$ngrokExe" }

# 2) ngrok 配置：优先用同目录 ngrok.yml 提取 token，生成标准 ssh 隧道配置
$srcYml = Join-Path $ScriptDir 'ngrok.yml'
if (Test-Path $srcYml) {
    $raw = [System.IO.File]::ReadAllText($srcYml, [System.Text.Encoding]::UTF8)
    $m = [regex]::Match($raw, 'authtoken:\s*(\S+)')
    $tok = if ($m.Success) { $m.Groups[1].Value } else { '' }
    if ($tok -and $tok -ne 'REPLACE_WITH_YOUR_NGROK_AUTHTOKEN') {
        $clean = "version: `"2`"`nauthtoken: $tok`ntunnels:`n  ssh:`n    proto: tcp`n    addr: 22`n"
        [System.IO.File]::WriteAllText($ngrokYml, $clean, [System.Text.Encoding]::UTF8)
        Log '[配置] 已从 ngrok.yml 提取 authtoken 并生成 ssh 隧道配置'
    } else { Die 'ngrok.yml 里找不到有效 authtoken' }
} elseif (Test-Path $ngrokYml) {
    $raw = [System.IO.File]::ReadAllText($ngrokYml, [System.Text.Encoding]::UTF8)
    if ($raw -match 'REPLACE_WITH_YOUR_NGROK_AUTHTOKEN') { Die 'ngrok_server.yml 仍是占位符' }
} else { Die "未找到 ngrok.yml 或 ngrok_server.yml，目录：$ScriptDir" }

# 3) 安装 OpenSSH（缺才装；优先用本地 OpenSSH-Win64.zip，不联网）
$sshdSvc = Get-Service sshd -ErrorAction SilentlyContinue
if ($sshdSvc -eq $null) {
    Log '[1/4] 未检测到 OpenSSH，开始安装...'
    if (-not (Test-Path $openSshZip)) {
        Log '本地未找到 OpenSSH-Win64.zip，尝试由服务器联网下载（已启用 TLS1.2）...'
        $urls = @(
          'https://github.com/PowerShell/Win32-OpenSSH/releases/latest/download/OpenSSH-Win64.zip',
          'https://ghproxy.net/https://github.com/PowerShell/Win32-OpenSSH/releases/latest/download/OpenSSH-Win64.zip'
        )
        $ok = $false
        foreach ($u in $urls) {
            try {
                Log "  尝试下载源：$u"
                (New-Object System.Net.WebClient).DownloadFile($u, $openSshZip)
                $ok = $true; break
            } catch {
                Warn "  该下载源失败：$($_.Exception.Message)"
            }
        }
        if (-not $ok) {
            Die "OpenSSH 联网下载失败。请手动下载 OpenSSH-Win64.zip 并放到 $ScriptDir 后重试（或浏览器下载后通过 RDP 映射盘拖入）"
        }
        Log '  OpenSSH 下载完成'
    }
    try {
        if (-not (Test-Path $openSshDir)) { New-Item -ItemType Directory -Path $openSshDir -Force | Out-Null }
        Log '  解压 OpenSSH ...'
        [System.IO.Compression.ZipFile]::ExtractToDirectory($openSshZip, $openSshDir)
        $installPs = Get-ChildItem $openSshDir -Recurse -Filter 'install-sshd.ps1' | Select-Object -First 1
        if ($installPs -ne $null) {
            & powershell -ExecutionPolicy Bypass -File $installPs.FullName
        }
        Log '[1/4] OpenSSH 解压并安装完成'
    } catch {
        Die "安装 OpenSSH 失败：$($_.Exception.Message)"
    }
} else {
    Log '[1/4] 已检测到 OpenSSH sshd 服务，跳过安装'
}

# 4) 配置 sshd：端口 + 密码登录
$sshdConfig = 'C:\ProgramData\ssh\sshd_config'
if (Test-Path $sshdConfig) {
    $cfg = [System.IO.File]::ReadAllText($sshdConfig, [System.Text.Encoding]::ASCII)
    if ($cfg -notmatch '(?m)^#?\s*Port\s') { $cfg += "`nPort $SshPort`n" }
    else { $cfg = [regex]::Replace($cfg, '(?m)^#?\s*Port\s+\d+', "Port $SshPort") }
    if ($cfg -match '(?m)^#?\s*PasswordAuthentication\s+no') {
        $cfg = [regex]::Replace($cfg, '(?m)^#?\s*PasswordAuthentication\s+no', 'PasswordAuthentication yes')
    } elseif ($cfg -notmatch '(?m)^#?\s*PasswordAuthentication\s+yes') {
        $cfg += "`nPasswordAuthentication yes`n"
    }
    [System.IO.File]::WriteAllText($sshdConfig, $cfg, [System.Text.Encoding]::ASCII)
    Log "[2/4] sshd 端口=$SshPort，已确保开启密码登录"
} else {
    Warn '未找到 sshd_config，跳过配置（OpenSSH 可能未正确安装）'
}

# 防火墙放行（ngrok 走出站反向隧道，实际外网访问不经此端口；仅本机防御层）
netsh advfirewall firewall add rule name='OpenSSH-Server-In-TCP' dir=in action=allow protocol=TCP localport=$SshPort 2>$null

# 5) nssm -> 注册 ngrok 为开机自启服务
Log '[3/4] 准备 nssm ...'
if (-not (Test-Path $nssmExe)) {
    if (-not (Test-Path $nssmZip)) { Die "未找到本地 nssm.zip（补丁包应包含），目录：$ScriptDir" }
    try {
        [System.IO.Compression.ZipFile]::ExtractToDirectory($nssmZip, $ScriptDir)
        $found = Get-ChildItem $ScriptDir -Recurse -Filter 'nssm.exe' | Select-Object -First 1
        if ($found -ne $null) { Copy-Item $found.FullName $nssmExe -Force }
    } catch {
        Die "解压 nssm 失败：$($_.Exception.Message)"
    }
}
if (-not (Test-Path $nssmExe)) { Die 'nssm.exe 仍未就绪' }
& $nssmExe install ngrok $ngrokExe ('start --all --config=' + $ngrokYml)
& $nssmExe set ngrok DisplayName 'Ngrok Tunnel'
& $nssmExe set ngrok Start SERVICE_AUTO_START
& $nssmExe set ngrok AppExit Default Restart

# 6) 启动服务
Log '[4/4] 启动 sshd + ngrok ...'
try {
    Set-Service sshd -StartupType Automatic -ErrorAction Stop
    Start-Service sshd -ErrorAction Stop
} catch {
    Warn "启动 sshd 失败：$($_.Exception.Message)（可能已运行，或需手动 net start sshd）"
}
& $nssmExe start ngrok

Write-Host ''
Write-Host '===== 完成 =====' -ForegroundColor Green
Write-Host "OpenSSH 监听端口: $SshPort  (账号 administrator / 你的 Windows 登录密码)"
Write-Host 'ngrok 已注册为开机自启服务，正在把 22 端口反穿透到公网'
Write-Host '下一步查看分配的公网地址（tcp://地址:端口）：'
Write-Host '   - 登录 ngrok.com -> Endpoints / Status 看 Forwarding 地址；'
Write-Host '   - 或在服务器临时跑一次： .\ngrok.exe start --all --config=.\ngrok_server.yml'
Write-Host '把那个 tcp://地址:端口 发给我，我就能从本机直接 scp 推文件上去了'
