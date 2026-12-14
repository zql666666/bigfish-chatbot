@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================================
echo   BigFatFish 守护启动 (崩溃自动拉起 / 日志见 logs\)
echo   停止: 运行 stop_bigfish.bat  或  新建 data\guard.stop
echo ============================================================
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0deploy\supervise.ps1" -WorkDir "%~dp0"
