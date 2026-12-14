@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
powershell.exe -ExecutionPolicy Bypass -NonInteractive -File "%~dp0supervise.ps1" -Python "%~dp0..\venv\Scripts\python.exe" -Script "%~dp0..\main.py" -WorkDir "%~dp0.." >> "%~dp0..\logs\bigfish.out.log" 2>&1
