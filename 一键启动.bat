@echo off
chcp 65001
cd /d "%~dp0"
echo ============================================================
echo   BigFatFish - one click launcher
echo   1) NapCat + QR watchdog  (scan QR to login)
echo   2) BigFatFish service    (auto restart)
echo ============================================================
start "NapCat Watchdog" "%~dp0napcat\napcat_watchdog.bat"
timeout /t 8 /nobreak >nul
start "BigFatFish" "%~dp0start_bigfish.bat"
echo.
echo Both started. Scan the QR image to finish NapCat login.
pause
