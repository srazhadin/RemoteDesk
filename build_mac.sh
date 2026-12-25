#!/usr/bin/env bash
# Скрипт сборки RemoteDesk.app для macOS (MacBook / iMac / Mac mini)
set -e
cd "$(dirname "$0")"

echo "=== [1/4] Проверка Python и установка зависимостей ==="
python3 -m pip install --upgrade pip
python3 -m pip install -r requirements.txt pyinstaller

echo "=== [2/4] Создание иконки ==="
python3 make_icon.py

ICON_ARG=""
if command -v iconutil >/dev/null 2>&1 && command -v sips >/dev/null 2>&1; then
    echo "Создание Apple ICNS иконки..."
    mkdir -p RemoteDesk.iconset
    sips -z 16 16     assets/icon.png --out RemoteDesk.iconset/icon_16x16.png
    sips -z 32 32     assets/icon.png --out RemoteDesk.iconset/icon_16x16@2x.png
    sips -z 32 32     assets/icon.png --out RemoteDesk.iconset/icon_32x32.png
    sips -z 64 64     assets/icon.png --out RemoteDesk.iconset/icon_32x32@2x.png
    sips -z 128 128   assets/icon.png --out RemoteDesk.iconset/icon_128x128.png
    sips -z 256 256   assets/icon.png --out RemoteDesk.iconset/icon_128x128@2x.png
    sips -z 256 256   assets/icon.png --out RemoteDesk.iconset/icon_256x256.png
    sips -z 512 512   assets/icon.png --out RemoteDesk.iconset/icon_256x256@2x.png
    iconutil -c icns RemoteDesk.iconset -o assets/icon.icns
    rm -rf RemoteDesk.iconset
    ICON_ARG="--icon assets/icon.icns"
fi

echo "=== [3/4] Сборка RemoteDesk.app ==="
python3 -m PyInstaller --noconfirm --clean --windowed --name RemoteDesk \
    $ICON_ARG \
    --add-data "assets:assets" \
    --osx-bundle-identifier "com.remotedesk.app" \
    --exclude-module matplotlib --exclude-module pandas --exclude-module scipy \
    main.py

echo "=== [4/4] Сборка RemoteDeskRelay ==="
python3 -m PyInstaller --noconfirm --clean --onefile --console --name RemoteDeskRelay \
    relay_server.py

echo ""
echo "=========================================================="
echo " Сборка успешно завершена!"
echo " Результаты в папке dist/:"
echo "   - dist/RemoteDesk.app  (приложение с графическим интерфейсом)"
echo "   - dist/RemoteDeskRelay (сервер ретрансляции для интернета)"
echo "=========================================================="
