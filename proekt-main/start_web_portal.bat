@echo off
setlocal
cd /d "%~dp0"

if "%WEB_ACCESS_MODE%"=="" set "WEB_ACCESS_MODE=lan"
set "FLASK_HOST=0.0.0.0"
if "%FLASK_PORT%"=="" set "FLASK_PORT=5000"

echo ==============================================================
echo   FaceAccess Web Portal (Data Plane - Same Wi-Fi / LAN Mode)
echo ==============================================================
echo   Only devices on the SAME Wi-Fi / LAN can access this portal.
echo   Try opening one of these URLs on phones/PCs on your Wi-Fi:
for /f "tokens=2 delims=:" %%A in ('ipconfig ^| findstr /i "IPv4"') do (
    for /f "tokens=* delims= " %%B in ("%%A") do (
        echo     http://%%B:%FLASK_PORT%/login.html
    )
)
echo.
echo   If another Wi-Fi device cannot open the page, run once as Admin:
echo     netsh advfirewall firewall add rule name="FaceAccess Web Portal TCP %FLASK_PORT%" dir=in action=allow protocol=TCP localport=%FLASK_PORT% profile=any
echo   Or click "Port Wi-Fi" inside FaceAccess.exe -^> Settings.
echo ==============================================================
echo.

where python >nul 2>&1
if %errorlevel%==0 (
    python run.py --host 0.0.0.0 --port %FLASK_PORT% --no-warmup
    goto :eof
)

where py >nul 2>&1
if %errorlevel%==0 (
    py -3 run.py --host 0.0.0.0 --port %FLASK_PORT% --no-warmup
    goto :eof
)

echo [ERROR] Python 3.10+ not found in PATH.
pause
