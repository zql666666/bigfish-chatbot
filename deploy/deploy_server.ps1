# ============================================================
# 大肥鱼 (BigFatFish) Windows 服务器一键部署脚本
# ------------------------------------------------------------
# 适用：Windows Server（2012R2 / 2016 / 2019 / 2022）
# 前置：已把本机 E:\大肥鱼 整个目录（含 napcat\）复制到服务器的
#       某个路径，例如 C:\Users\Administrator\Desktop\大肥鱼
# 用法（在服务器上，以【管理员】身份打开 PowerShell）：
#   cd <项目根>\deploy
#   powershell -ExecutionPolicy Bypass -File .\deploy_server.ps1 -Server
# ------------------------------------------------------------
# 设计要点（踩过的坑，勿回退）：
#  * Python 探测必须把 venv 自身解释器放进候选，否则误判“未安装”而去下载，
#    而 2012R2 的 TLS 太弱，Invoke-WebRequest 必失败。
#  * pip 走国内清华镜像，境外 files.pythonhosted.org 拉大 wheel 会被重置/超时。
#  * $ErrorActionPreference 不能设 Stop：schtasks 删除不存在的任务会往 stderr
#    写“系统找不到指定的文件”，PowerShell 会把它升级成终止错误，脚本直接崩。
#  * schtasks /TR 里不能出现 >> / 2>&1 / 嵌套引号：会被当普通文本存进任务动作，
#    导致任务运行报“系统找不到指定的文件”。改用 bat 启动器承载重定向。
#  * bat 内容保持纯 ASCII，用 %~dp0 相对定位，规避中文路径编码问题。
# ============================================================
[CmdletBinding()]
param(
    # 安全开关：必须显式加 -Server 才会真正执行，避免在本机误跑
    [switch]$Server
)

if (-not $Server) {
    Write-Warning "这不是在服务器上运行。请 RDP 进服务器后，以管理员身份执行： .\deploy_server.ps1 -Server"
    Write-Warning "（脚本已退出，未做任何改动）"
    exit 0
}

# 注意：Keep Continue. Native tools (schtasks/pip) write to stderr on benign
# conditions; with "Stop" those become terminating errors and abort the deploy.
$ErrorActionPreference = "Continue"

$DEPLOY_DIR = Split-Path -Parent $MyInvocation.MyCommand.Definition
$ROOT = Split-Path -Parent $DEPLOY_DIR
Write-Host "============================================"
Write-Host " 大肥鱼服务器部署  |  项目根: $ROOT"
Write-Host "============================================"

# 0) 基础检查
if (-not (Test-Path (Join-Path $ROOT "main.py"))) { throw "未在项目根找到 main.py，请确认把整个大肥鱼目录复制过来了" }
if (-not (Test-Path (Join-Path $ROOT "requirements.txt"))) { throw "未找到 requirements.txt" }
$supervise = Join-Path $DEPLOY_DIR "supervise.ps1"
if (-not (Test-Path $supervise)) { throw "缺少 deploy\supervise.ps1（守护脚本），任务注册后会秒退，请先补上此文件" }
$venvPy = Join-Path $ROOT "venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) { throw "缺少 venv\Scripts\python.exe，请先创建虚拟环境" }

# 1) 确认 Python 3.11（venv 自身即 3.11，优先认它，绝不去下载安装）
$pythonCmd = $null
$pyCandidates = @($venvPy, 'python', 'python3', 'D:\python.exe', 'C:\Python311\python.exe',
                  'C:\Program Files\Python311\python.exe', 'C:\Python311-32\python.exe')
foreach ($c in $pyCandidates) {
    if ($c -ne 'python' -and $c -ne 'python3' -and -not (Test-Path $c)) { continue }
    try {
        $v = & $c --version 2>&1
        if ($v -match "Python 3\.(1[01])\.") { $pythonCmd = $c; break }
    } catch {}
}
if ($pythonCmd) {
    Write-Host ("[1/5] 检测到 Python: " + $pythonCmd) -ForegroundColor Green
} else {
    Write-Warning "[1/5] 未找到 Python 3.11 系统解释器，但 venv 可用，继续部署（跳过安装）"
}
# 仅为兜底：真需要下载时，强制打开 TLS1.2（2012R2 默认不启用）
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch {}

# 2) 依赖：已满足则跳过联网；否则走清华镜像，失败再回退默认源
$reqOk = $false
try {
    & $venvPy -c "import fastapi,openai,websockets,apscheduler,yaml,dotenv,httpx,cryptography,bs4,lxml,uvicorn,requests" 2>&1 | Out-Null
    if ($LASTEXITCODE -eq 0) { $reqOk = $true }
} catch { $reqOk = $false }

if ($reqOk) {
    Write-Host "[2/5] venv 已满足全部依赖，跳过联网安装" -ForegroundColor Green
} else {
    Write-Host "[2/5] 安装 Python 依赖（清华镜像）..." -ForegroundColor Yellow
    & $venvPy -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple --timeout 60 -r (Join-Path $ROOT "requirements.txt") -q
    if ($LASTEXITCODE -ne 0) {
        Write-Host "      清华源失败，回退默认源重试..." -ForegroundColor Yellow
        & $venvPy -m pip install --timeout 60 -r (Join-Path $ROOT "requirements.txt") -q
    }
    if ($LASTEXITCODE -ne 0) { throw "pip 安装依赖失败，请检查网络后重跑" }
    Write-Host "      依赖安装完成" -ForegroundColor Green
}

New-Item -ItemType Directory -Force -Path (Join-Path $ROOT "logs") | Out-Null

# 3) 以【bat 启动器 + 任务计划程序】实现 24h 常驻、崩溃自动拉起
#    /TR 只指向一个纯路径 bat，日志重定向放在 bat 内部，规避 schtasks 元字符/引号坑。
function Register-BotTask($name, $scriptRel, $workRel, $logRel) {
    $bat = Join-Path $DEPLOY_DIR ("run_" + ($name -replace '[^a-zA-Z0-9]', '_') + ".bat")
    # 纯 ASCII 内容：%~dp0 = deploy\，.. = 项目根。中文路径由 cmd 运行时展开，不写进文件。
    # PYTHONIOENCODING=utf-8 是必须的：服务器 GBK 代码页下，main.py 打印 emoji(🐟)
    # 会抛 UnicodeEncodeError 导致进程退出、supervise 无限重启。见 2026-11-04 排障。
    $body = 'powershell.exe -ExecutionPolicy Bypass -NonInteractive -File "%~dp0supervise.ps1" ' +
            '-Python "%~dp0..\venv\Scripts\python.exe" ' +
            ('-Script "%~dp0..\{0}" ' -f $scriptRel) +
            ('-WorkDir "%~dp0..\{0}" ' -f $workRel) +
            ('>> "%~dp0..\{0}" 2>&1' -f $logRel)
    # 用 .NET 直写 ASCII 字节：Set-Content 在 2012R2/PS4.0 + 中文路径下会静默失败，
    # 导致任务指向不存在的 bat（2026-11-04 实测踩坑）。不要用 Set-Content 生成 bat。
    $batLines = @('@echo off', 'chcp 65001 >nul', 'set PYTHONIOENCODING=utf-8', 'set PYTHONUTF8=1', $body)
    [System.IO.File]::WriteAllText($bat, ($batLines -join "`r`n") + "`r`n", [System.Text.Encoding]::ASCII)
    if (-not (Test-Path $bat)) { throw ("启动器生成失败: " + $bat) }

    # 删除同名旧任务（不存在时会写 stderr，Continue 下不会终止）
    & schtasks.exe /Delete /TN $name /F 2>&1 | Out-Null
    Start-Sleep -Seconds 1
    # /SC ONSTART + /RU SYSTEM：开机即运行，无需登录；/RL HIGHEST：最高权限
    & schtasks.exe /Create /TN $name /TR $bat /SC ONSTART /RU SYSTEM /RL HIGHEST /F 2>&1 |
        ForEach-Object { Write-Host ("    [schtasks] " + $_) }
    if ($LASTEXITCODE -ne 0) { Write-Warning ("任务创建失败: " + $name) }
    return $bat
}

Write-Host "[3/5] 注册开机自启任务..." -ForegroundColor Yellow
Register-BotTask "bigfish" 'main.py' '.' 'logs\bigfish.out.log' | Out-Null
Write-Host "      已注册：bigfish（机器人本体，崩溃自动重启）" -ForegroundColor Green

Write-Host "[4/5] 启动大肥鱼任务..." -ForegroundColor Yellow
& schtasks.exe /Run /TN "bigfish" 2>&1 | ForEach-Object { Write-Host ("    " + $_) }
Start-Sleep -Seconds 3
& schtasks.exe /Query /TN "bigfish" /FO LIST 2>&1 | Select-String "Status|TaskName" | ForEach-Object { Write-Host ("    " + $_.Line) }

# 5) NapCat 必须由【用户桌面会话】手动启动，不能注册成 SYSTEM 服务：
#    - SYSTEM 在 Session 0 无桌面，QQ/NapCat 图形进程拉不起来（3001 永远不监听）
#    - 且 qr_keepalive.py 检测不到 NapCat 时会 taskkill /F /IM QQ.exe，
#      会误杀用户手动启动的 QQ，导致永远登不上
#    见 napcat\qr_keepalive.py 顶部说明。故这里主动清理掉可能残留的旧任务。
Write-Host "[5/5] 清理 SYSTEM 下的 NapCat 任务（改由桌面会话手动启动）..." -ForegroundColor Yellow
& schtasks.exe /End /TN "bigfish-napcat" 2>&1 | Out-Null
& schtasks.exe /Delete /TN "bigfish-napcat" /F 2>&1 | Out-Null
Write-Host "      已清理 bigfish-napcat（避免误杀 QQ.exe）" -ForegroundColor Green

# 重新 Run bigfish，确保加载最新 supervise.ps1（日志可正常落盘）
& schtasks.exe /End /TN "bigfish" 2>&1 | Out-Null
Start-Sleep -Seconds 2
& schtasks.exe /Run /TN "bigfish" 2>&1 | ForEach-Object { Write-Host ("    " + $_) }

Write-Host "============================================"
Write-Host " 部署脚本执行完毕"
Write-Host ""
Write-Host " 【还需你本人做一步 · 无法自动化】"
Write-Host "   在服务器【桌面】上双击:  napcat\扫码助手.bat  (或 一键启动.bat)"
Write-Host "   然后用手机 QQ 扫描弹出的二维码登录机器人账号。"
Write-Host "   登录后 NapCat 监听 127.0.0.1:3001，bigfish 会自动连上。"
Write-Host "   扫码一次后会话会被记住，后续重启自动登录。"
Write-Host ""
Write-Host " 说明: NapCat 必须在有桌面的用户会话里跑；SYSTEM 服务会话拉不起 QQ。"
Write-Host "       本项目 qr_keepalive.py 顶部注释亦明确要求用户手动启动。"
Write-Host " 日志: logs\bigfish.out.log"
Write-Host " 服务: schtasks /Run|/End /TN bigfish  (开机自启已配好)"
Write-Host "============================================"
