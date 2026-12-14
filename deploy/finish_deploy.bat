@echo off
setlocal
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"
if /i "%~1"=="napcat" goto :napcat

echo ============================================================
echo   BigFatFish  -  FINAL FIX + START   (v2, path-independent)
echo   Double-click this file ANYWHERE on the server desktop.
echo ============================================================
echo.
call :detect
if not defined ROOT goto :noroot
echo ROOT = %ROOT%
echo.

echo [1/6] Stop stale python / supervise processes ...
wmic process where "name='python.exe'" call terminate >nul 2>&1
wmic process where "CommandLine like '%%supervise.ps1%%'" call terminate >nul 2>&1
schtasks /End /TN bigfish >nul 2>&1
schtasks /Delete /TN bigfish-napcat /F >nul 2>&1
ping -n 3 127.0.0.1 >nul

echo [2/6] Clear old crash-loop log ...
del /q "%ROOT%\logs\bigfish.out.log" >nul 2>&1
if not exist "%ROOT%\logs" md "%ROOT%\logs" >nul 2>&1

echo [3/6] Start bigfish service (SYSTEM, 24h, auto-restart) ...
schtasks /Run /TN bigfish
ping -n 4 127.0.0.1 >nul

echo [4/6] Start NapCat QR watchdog in THIS desktop session ...
start "NapCat Watchdog" "%~f0" napcat

echo [5/6] Waiting 20s for the QR code to be generated ...
ping -n 21 127.0.0.1 >nul

echo [6/6] Copy QR to ASCII path C:\bigfish_bridge\qr.png ...
if not exist "C:\bigfish_bridge" md "C:\bigfish_bridge" >nul 2>&1
del /q "C:\bigfish_bridge\qr.png" >nul 2>&1
for /r "%ROOT%\napcat" %%F in (qrcode.png) do if exist "%%F" copy /y "%%F" "C:\bigfish_bridge\qr.png" >nul 2>&1
if exist "C:\bigfish_bridge\qr.png" (echo QR_OK  - file is ready) else (echo QR_PENDING - watchdog still working, check the other window)

echo.
echo ---- python processes ----
wmic process where "name='python.exe'" get ProcessId,CommandLine /format:list 2>nul | findstr /i "CommandLine ProcessId"
echo.
echo ============================================================
echo   DONE.  Keep the "NapCat Watchdog" window OPEN.
echo   A QR image window should pop up - scan it with phone QQ.
echo   After login NapCat listens on 127.0.0.1:3001
echo   and the bigfish service connects automatically.
echo.
echo   QR copy : C:\bigfish_bridge\qr.png
echo   Bot log : %ROOT%\logs\bigfish.out.log
echo ============================================================
echo.
pause
goto :eof

:napcat
call :detect
if not defined ROOT goto :noroot
cd /d "%ROOT%\napcat"
if errorlevel 1 (
  echo PATH_ERROR - cannot cd to napcat folder
  pause
  exit /b 1
)
echo ============================================================
echo   NapCat QR watchdog  (KEEP THIS WINDOW OPEN)
echo   ROOT = %ROOT%
echo   A QR image will pop up - scan it with phone QQ.
echo ============================================================
"%ROOT%\venv\Scripts\python.exe" -u "%ROOT%\napcat\qr_keepalive.py"
echo.
echo Watchdog stopped.
pause
goto :eof

:noroot
echo ERROR: cannot locate the BigFatFish project root.
echo Looked for main.py + napcat\qr_keepalive.py under:
echo   - %~dp0..
echo   - C:\Users\Administrator\Desktop\*
echo   - C:\bigfish
pause
exit /b 1

:detect
set "ROOT="
if exist "%~dp0..\main.py" if exist "%~dp0..\napcat\qr_keepalive.py" set "ROOT=%~dp0.."
if not defined ROOT for /d %%D in ("C:\Users\Administrator\Desktop\*") do if exist "%%~fD\napcat\qr_keepalive.py" set "ROOT=%%~fD"
if not defined ROOT if exist "C:\bigfish\main.py" set "ROOT=C:\bigfish"
exit /b 0
