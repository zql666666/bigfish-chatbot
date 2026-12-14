@echo off
rem ============================================================
rem  大肥鱼 Windows 服务化安装脚本（nssm 版）
rem  效果：开机自启 + 崩溃/退出自动重启 = 真正 24h 待机
rem  前置：1) 安装 Python 并加入 PATH  2) pip install -r requirements.txt
rem        3) 下载 nssm 并加入 PATH  https://nssm.cc
rem ============================================================
where nssm >nul 2>&1 || (echo [错误] 未找到 nssm，请先下载并加入 PATH: https://nssm.cc & exit /b 1)

for /f "delims=" %%i in ('where python') do set PY=%%i
set "DIR=E:/大肥鱼"

nssm install bigfish "%PY%" "%DIR%/main.py"
nssm set bigfish AppDirectory "%DIR%"
nssm set bigfish DisplayName "大肥鱼 BigFatFish Bot"
nssm set bigfish Description "多平台智能中枢（QQ/微信/B站/抖音/Telegram）"
nssm set bigfish AppStdout "%DIR%/logs/bigfish.out.log"
nssm set bigfish AppStderr "%DIR%/logs/bigfish.err.log"
nssm set bigfish AppExit Default Restart
nssm start bigfish

echo.
echo [OK] 大肥鱼已安装为 Windows 服务并启动（崩溃自动重启 / 开机自启）
echo      查看日志：type %DIR%/logs/bigfish.out.log
echo      停止服务：nssm stop bigfish
echo      卸载服务：nssm remove bigfish confirm
pause
