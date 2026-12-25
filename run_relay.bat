@echo off
title RemoteDesk Relay Server (Port 7071)
cd /d "%~dp0"
echo ========================================================
echo   RemoteDesk Relay Server (Global 9-digit ID Routing)
echo   Port: 7071  (Linked with Playit tunnel: 39110)
echo ========================================================
echo.
if exist dist\RemoteDeskRelay.exe (
    dist\RemoteDeskRelay.exe --port 7071
) else (
    python relay_server.py --port 7071
)
pause
