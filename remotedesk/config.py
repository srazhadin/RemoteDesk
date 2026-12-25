"""Persistent settings stored in %APPDATA%\\RemoteDesk\\config.json."""
import json
import os
import secrets
import socket
import sys
import threading

from . import GITHUB_REPO
from .net import DIRECT_PORT, RELAY_PORT

if sys.platform == "win32":
    CONFIG_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "RemoteDesk")
elif sys.platform == "darwin":
    CONFIG_DIR = os.path.expanduser("~/Library/Application Support/RemoteDesk")
else:
    CONFIG_DIR = os.path.expanduser("~/.config/RemoteDesk")

CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")


def _new_id():
    return str(secrets.randbelow(900_000_000) + 100_000_000)


DEFAULTS = {
    "id": "",
    "secret": "",
    "name": "",
    "relay_host": "malls-retro.tun.ply.gg",
    "relay_port": 39110,
    "direct_port": DIRECT_PORT,
    "accept_incoming": True,
    "quality": "balanced",
    "github_repo": GITHUB_REPO,
    "auto_check_updates": True,
    "recent": [],          # [{"target": "...", "name": "..."}]
    "download_dir": os.path.join(os.path.expanduser("~"), "Downloads"),
}


class Config:
    def __init__(self):
        self._lock = threading.Lock()
        self.data = dict(DEFAULTS)
        self.load()
        changed = False
        if not self.data.get("id"):
            self.data["id"] = _new_id()
            changed = True
        if not self.data.get("secret"):
            self.data["secret"] = secrets.token_hex(16)
            changed = True
        if not self.data.get("name"):
            self.data["name"] = os.environ.get("USERNAME") or os.environ.get("USER") or socket.gethostname()
            changed = True
        if not self.data.get("github_repo") and GITHUB_REPO:
            self.data["github_repo"] = GITHUB_REPO
            changed = True
        if changed:
            self.save()

    def load(self):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                self.data.update(loaded)
        except (OSError, ValueError):
            pass

    def save(self):
        with self._lock:
            try:
                os.makedirs(CONFIG_DIR, exist_ok=True)
                tmp = CONFIG_PATH + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self.data, f, ensure_ascii=False, indent=2)
                os.replace(tmp, CONFIG_PATH)
            except OSError:
                pass

    def __getitem__(self, key):
        return self.data.get(key, DEFAULTS.get(key))

    def __setitem__(self, key, value):
        self.data[key] = value

    def regenerate_id(self):
        self.data["id"] = _new_id()
        self.save()

    def add_recent(self, target, name=""):
        rec = [r for r in self.data.get("recent", []) if r.get("target") != target]
        rec.insert(0, {"target": target, "name": name})
        self.data["recent"] = rec[:20]
        self.save()


def format_id(i):
    s = str(i)
    return " ".join(s[k:k + 3] for k in range(0, len(s), 3))
