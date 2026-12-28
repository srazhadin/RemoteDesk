@echo off
cd /d "%~dp0"
taskkill /F /IM RemoteDesk.exe /T 2>nul
taskkill /F /IM RemoteDeskRelay.exe /T 2>nul

if exist dist\RemoteDesk.exe (
    del /f /q dist\RemoteDesk.exe 2>nul || (
        move /y dist\RemoteDesk.exe dist\RemoteDesk.old.exe >nul 2>nul
        del /f /q dist\RemoteDesk.old.exe >nul 2>nul
    )
)
if exist dist\RemoteDeskRelay.exe (
    del /f /q dist\RemoteDeskRelay.exe 2>nul || (
        move /y dist\RemoteDeskRelay.exe dist\RemoteDeskRelay.old.exe >nul 2>nul
        del /f /q dist\RemoteDeskRelay.old.exe >nul 2>nul
    )
)

echo === Installing dependencies ===
python -m pip install -r requirements.txt pyinstaller
if errorlevel 1 goto err
python make_icon.py
if errorlevel 1 goto err

echo === Building RemoteDesk.exe ===
python -m PyInstaller --noconfirm --clean --onefile --windowed --name RemoteDesk --icon assets\icon.ico --add-data "assets\icon.ico;assets" --hidden-import dxcam --hidden-import cv2 --hidden-import comtypes --hidden-import certifi --collect-data certifi --hidden-import av --hidden-import pystray --exclude-module matplotlib --exclude-module pandas --exclude-module scipy main.py
if errorlevel 1 goto err

echo === Building RemoteDeskRelay.exe ===
python -m PyInstaller --noconfirm --clean --onefile --console --name RemoteDeskRelay --icon assets\icon.ico relay_server.py
if errorlevel 1 goto err

echo.
echo DONE. Executables are in the dist folder.
exit /b 0

:err
echo BUILD FAILED
exit /b 1
