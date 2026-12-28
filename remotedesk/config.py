"""Persistent settings stored in %APPDATA%\\RemoteDesk\\config.json."""
import hashlib
import hmac
import json
import os
import secrets
import socket
import sys
import threading
import time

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
    "quality": "auto",
    "hw_accel": True,
    "github_repo": GITHUB_REPO,
    "auto_check_updates": True,
    "minimize_to_tray": True,
    "unattended_password_hash": "",
    "unattended_salt": "",
    "favorites": [],       # [{"target": "...", "name": "...", "mac": "...", "note": "..."}]
    "recent": [],          # [{"target": "...", "name": "..."}]
    "trusted_peers": {},   # {peer_id: {"name": ..., "token_hash": ..., "perms": ..., "added_at": ...}}
    "trusted_tokens": {},  # {normalized_target: token}
    "download_dir": os.path.join(os.path.expanduser("~"), "Downloads"),
}


def _norm_target(target):
    t = str(target or "").strip()
    if t.replace(" ", "").isdigit():
        return t.replace(" ", "")
    return t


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

    # ------------------------------------------------------------------ trusted peers
    def grant_trusted_peer(self, peer_id, name, perms):
        pid = str(peer_id or "").strip()
        if not pid:
            return ""
        token = secrets.token_hex(32)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        peers = dict(self.data.get("trusted_peers") or {})
        peers[pid] = {
            "name": str(name or pid),
            "token_hash": token_hash,
            "perms": dict(perms or {}),
            "added_at": time.time(),
        }
        self.data["trusted_peers"] = peers
        self.save()
        return token

    def verify_trusted_peer(self, peer_id, token):
        pid = str(peer_id or "").strip()
        if not pid or not token:
            return None
        peers = self.data.get("trusted_peers") or {}
        entry = peers.get(pid)
        if not isinstance(entry, dict):
            return None
        expected = entry.get("token_hash") or ""
        actual = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
        if expected and hmac.compare_digest(actual, expected):
            return entry
        return None

    def is_trusted_peer(self, peer_id):
        return str(peer_id or "").strip() in (self.data.get("trusted_peers") or {})

    def revoke_trusted_peer(self, peer_id):
        pid = str(peer_id or "").strip()
        peers = dict(self.data.get("trusted_peers") or {})
        if pid in peers:
            del peers[pid]
            self.data["trusted_peers"] = peers
            self.save()

    def save_trust_token(self, keys, token):
        if not token:
            return
        tokens = dict(self.data.get("trusted_tokens") or {})
        changed = False
        for k in keys:
            nk = _norm_target(k)
            if nk and tokens.get(nk) != token:
                tokens[nk] = token
                changed = True
        if changed:
            self.data["trusted_tokens"] = tokens
            self.save()

    def get_trust_token(self, target):
        nk = _norm_target(target)
        if not nk:
            return ""
        return (self.data.get("trusted_tokens") or {}).get(nk, "")

    def remove_trust_token(self, keys):
        tokens = dict(self.data.get("trusted_tokens") or {})
        changed = False
        for k in keys:
            nk = _norm_target(k)
            if nk and nk in tokens:
                del tokens[nk]
                changed = True
        if changed:
            self.data["trusted_tokens"] = tokens
            self.save()

    # ------------------------------------------------------------------ unattended access
    def set_unattended_password(self, password: str):
        pw = str(password or "")
        if not pw:
            self.data["unattended_password_hash"] = ""
            self.data["unattended_salt"] = ""
        else:
            salt = secrets.token_hex(16)
            h = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt.encode("utf-8"), 100_000).hex()
            self.data["unattended_salt"] = salt
            self.data["unattended_password_hash"] = h
        self.save()

    def has_unattended_password(self) -> bool:
        return bool(self.data.get("unattended_password_hash") and self.data.get("unattended_salt"))

    def verify_unattended_password(self, password: str) -> bool:
        h = self.data.get("unattended_password_hash") or ""
        salt = self.data.get("unattended_salt") or ""
        pw = str(password or "")
        if not h or not salt or not pw:
            return False
        actual = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt.encode("utf-8"), 100_000).hex()
        return hmac.compare_digest(actual, h)

    # ------------------------------------------------------------------ favorites / address book
    def add_favorite(self, target: str, name: str = "", mac: str = "", note: str = ""):
        nt = _norm_target(target)
        if not nt:
            return
        favs = [f for f in (self.data.get("favorites") or []) if _norm_target(f.get("target")) != nt]
        favs.insert(0, {
            "target": str(target).strip(),
            "name": str(name or target).strip(),
            "mac": str(mac or "").strip(),
            "note": str(note or "").strip(),
        })
        self.data["favorites"] = favs[:100]
        self.save()

    def remove_favorite(self, target: str):
        nt = _norm_target(target)
        favs = [f for f in (self.data.get("favorites") or []) if _norm_target(f.get("target")) != nt]
        self.data["favorites"] = favs
        self.save()


def format_id(i):
    s = str(i)
    return " ".join(s[k:k + 3] for k in range(0, len(s), 3))
