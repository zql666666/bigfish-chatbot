@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PIDFILE=%~dp0data\guard.pid"
if not exist "%PIDFILE%" (
  echo 未找到 data\guard.pid，守护进程可能没在运行。
  echo 若只是想请求停机，可手动建一个空文件: %~dp0data\guard.stop
  pause
  exit /b 1
)
set /p GUARDPID=<%PIDFILE%
echo 正在停止大肥鱼守护 (PID %GUARDPID%) 及其子进程...
taskkill /PID %GUARDPID% /T /F
if errorlevel 1 (
  echo taskkill 失败：进程可能已退出，或权限不足。
) else (
  echo 已发送停止信号。如需重新运行，双击 start_bigfish.bat。
)
echo （若想永久停机，建议同时删掉 data\guard.stop 以便下次正常自启）
pause
