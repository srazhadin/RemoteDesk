#!/usr/bin/env bash
# Запуск RemoteDesk напрямую из исходного кода на macOS
cd "$(dirname "$0")"
python3 -m pip install -r requirements.txt
python3 main.py
