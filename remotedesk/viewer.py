"""Viewer side: connects to a remote host, shows its screen and forwards input."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
import secrets
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

try:
    import cv2
    import numpy as np
    HAS_CV2 = True
except ImportError:
    HAS_CV2 = False

from . import winapi
from .capture import HAS_AV, H264Decoder, decode_frame
from .config import format_id
from .gl_view import GLVideoView, HAS_GL
from .net import (DIRECT_PORT, ConnectionClosed, SecureConn, discover_lan, is_id,
                  parse_address, relay_connect)
from .ui_common import (ACCENT, BG, FG, GREEN, MUTED, PANEL, ChatWindow, center, human_size)
import socket

def _remote_basename(remote_path):
    return str(remote_path or "").rstrip("\\/").replace("\\", "/").rsplit("/", 1)[-1] or "file"

KEYSYM_VK = {
    "Shift_R": 0xA1, "Control_R": 0xA3, "Alt_R": 0xA5, "Shift_L": 0xA0,
    "Control_L": 0xA2, "Alt_L": 0xA4, "Win_L": 0x5B, "Win_R": 0x5C, "App": 0x5D,
    "Meta_L": 0x5B, "Meta_R": 0x5C, "Super_L": 0x5B, "Super_R": 0x5C,
    "Return": 0x0D, "KP_Enter": 0x0D, "BackSpace": 0x08, "Tab": 0x09,
    "Escape": 0x1B, "space": 0x20, "Delete": 0x2E, "Insert": 0x2D,
    "Home": 0x24, "End": 0x23, "Prior": 0x21, "Next": 0x22,
    "Left": 0x25, "Up": 0x26, "Right": 0x27, "Down": 0x28,
    "Caps_Lock": 0x14, "Num_Lock": 0x90, "Print": 0x2C, "Pause": 0x13,
    "minus": 0xBD, "underscore": 0xBD, "equal": 0xBB, "plus": 0xBB,
    "bracketleft": 0xDB, "braceleft": 0xDB, "bracketright": 0xDD, "braceright": 0xDD,
    "backslash": 0xDC, "bar": 0xDC, "semicolon": 0xBA, "colon": 0xBA,
    "apostrophe": 0xDE, "quotedbl": 0xDE, "comma": 0xBC, "less": 0xBC,
    "period": 0xBE, "greater": 0xBE, "slash": 0xBF, "question": 0xBF,
    "grave": 0xC0, "asciitilde": 0xC0,
    **{f"F{i}": 0x6F + i for i in range(1, 13)},
    **{str(i): 0x30 + i for i in range(10)},
    **{chr(c): c for c in range(ord("A"), ord("Z") + 1)},
    **{chr(c): c - 32 for c in range(ord("a"), ord("z") + 1)},
}
QUALITY_NAMES = {
    "auto": "Авто (как в AnyDesk)",
    "ultra": "Ультра (144 FPS, мин. пинг)",
    "speed": "Скорость (144 FPS, 1080p)",
    "balanced": "Баланс (120 FPS)",
    "best": "Лучшее качество (60 FPS)",
}


class ViewerSession:
    """Network side of an outgoing session. UI calls are marshalled via app.ui()."""

    def __init__(self, app, target, code, trust_token=""):
        self.app = app
        self.cfg = app.cfg
        self.target = target.strip()
        self.code = code.strip()
        self.trust_token = trust_token or app.cfg.get_trust_token(self.target)
        self.conn = None
        self.window = None
        self.status_dialog = None
        self.remote_name = self.target
        self.remote_id = ""
        self.native_cursor = False
        self.codec = "jpeg"
        self.encoder_name = ""
        self.use_gl = False
        self.h264_dec = None
        self.rec_writer = None
        self.rec_path = ""
        self.rec_started_at = 0.0
        self.rec_size = None
        self.rec_lock = threading.Lock()
        self.perms = {}
        self.monitors = []
        self.closed = False
        self.cancelled = False
        self.image = None
        self.cv_frame = None
        self.img_lock = threading.Lock()
        self._dec_pool = ThreadPoolExecutor(max_workers=4)
        self.img_dirty = False
        self.cursor_dirty = False
        self.target_size = None
        self.scaled_image = None
        self.scaled_size = None
        self.cursor = (-1.0, -1.0)
        self.frames = 0
        self.rtt = None
        self.downloads = {}
        self.uploads = {}
        self.file_manager = None

    # ------------------------------------------------------------------ connect
    def start(self):
        self.status_dialog = ConnectDialog(self.app.root, self)
        threading.Thread(target=self._run, daemon=True).start()

    def _status(self, text):
        self.app.ui(lambda: self.status_dialog and self.status_dialog.set_text(text))

    def _open_socket(self):
        if is_id(self.target):
            tid = self.target.replace(" ", "")
            if tid == str(self.cfg["id"]):
                raise ConnectionError("Нельзя подключиться к самому себе")
            self._status("Поиск в локальной сети...")
            found = discover_lan(0.35, tid)
            for f in found:
                if f["id"] == tid:
                    self._status(f"Найден в локальной сети: {f['ip']}")
                    self.remote_name = f.get("name") or tid
                    return socket.create_connection((f["ip"], f["port"]), timeout=10)
            relay = (self.cfg["relay_host"] or "").strip()
            if not relay:
                raise ConnectionError(f"Компьютер с ID {format_id(tid)} не найден в локальной сети.\n\n"
                                      "Для подключения по ID через интернет укажите Relay-сервер в ⚙ Настройках "
                                      "(например, relay.myvps.com или IP вашего сервера) либо введите прямой IP-адрес.")
            self._status(f"Подключение через relay-сервер {relay}...")
            return relay_connect(relay, int(self.cfg["relay_port"]), tid)
        host, port = parse_address(self.target, DIRECT_PORT)
        self._status(f"Подключение к {host}:{port}...")
        return socket.create_connection((host, port), timeout=10)

    def _run(self):
        try:
            sock = self._open_socket()
            if self.cancelled:
                sock.close()
                return
            self.conn = SecureConn(sock, "viewer")
            self._status("Установка защищённого соединения...")
            self.conn.handshake()
            hello = {"t": "hello", "name": self.cfg["name"], "id": self.cfg["id"], "code": self.code,
                     "codecs": ["h264", "jpeg"] if HAS_AV else ["jpeg"]}
            if self.trust_token:
                hello["trust_token"] = self.trust_token
            self.conn.send_json(hello)
            self.conn.sock.settimeout(120)
            while True:
                kind, payload = self.conn.recv()
                if kind != b"J":
                    continue
                m = json.loads(payload.decode("utf-8"))
                t = m.get("t")
                if t == "waiting":
                    self._status("Ожидание подтверждения удалённого пользователя...\n"
                                 f"Код безопасности: {self.conn.fingerprint}")
                elif t == "reject":
                    raise ConnectionError(m.get("reason", "Подключение отклонено"))
                elif t == "accept":
                    break
            self.conn.sock.settimeout(None)
            self.perms = m.get("perms", {})
            self.monitors = m.get("monitors", [])
            self.remote_name = m.get("name") or self.remote_name
            self.remote_id = m.get("id", "")
            self.native_cursor = bool(m.get("native_cursor", False))
            self.codec = m.get("codec", "jpeg")
            if self.codec == "h264" and HAS_AV:
                self.h264_dec = H264Decoder()
            if m.get("trust_token"):
                self.cfg.save_trust_token([self.target, self.remote_id], m["trust_token"])
                self.app.ui(self.app.refresh_recent)
                self.app.ui(self.app._update_trust_hint)
            self.app.ui(self._on_accepted)
            self.conn.send_json({"t": "settings", "quality": self.cfg["quality"]})
            threading.Thread(target=self._ping_loop, daemon=True).start()
            self._recv_loop()
        except Exception as e:
            if not self.cancelled and not self.closed:
                msg = str(e) if isinstance(e, (ConnectionError, ConnectionClosed)) else f"{type(e).__name__}: {e}"
                if isinstance(e, socket.timeout):
                    msg = "Время ожидания истекло"
                elif isinstance(e, ConnectionRefusedError):
                    msg = "Удалённый компьютер отказал в соединении (программа не запущена?)"
                self.app.ui(self._on_error, msg)
        finally:
            self.closed = True
            if self.conn:
                self.conn.close()
            for d in self.downloads.values():
                try:
                    d["file"].close()
                except Exception:
                    pass

    def _on_accepted(self):
        if self.status_dialog:
            self.status_dialog.close()
            self.status_dialog = None
        if self.cancelled:
            self.disconnect()
            return
        self.cfg.add_recent(self.target, self.remote_name)
        self.app.refresh_recent()
        self.window = ViewerWindow(self.app, self)
        self.app.viewer_sessions.append(self)

    def _on_error(self, msg):
        if self.status_dialog:
            self.status_dialog.close()
            self.status_dialog = None
        if self.window:
            self.window.on_closed(msg)
        else:
            messagebox.showerror("Подключение", msg, parent=self.app.root)

    def cancel(self):
        self.cancelled = True
        if self.conn:
            try:
                self.conn.send_json({"t": "bye"})
            except Exception:
                pass
            self.conn.close()

    def disconnect(self):
        self.closed = True
        if self.conn:
            try:
                self.conn.send_json({"t": "bye"})
            except Exception:
                pass
            self.conn.close()
        self.stop_recording()
        if self.h264_dec:
            self.h264_dec.close()
            self.h264_dec = None
        if self in self.app.viewer_sessions:
            self.app.viewer_sessions.remove(self)
        try:
            self._dec_pool.shutdown(wait=False)
        except Exception:
            pass

    def send(self, obj):
        if self.closed or not self.conn:
            return False
        try:
            self.conn.send_json(obj)
            return True
        except Exception:
            return False

    # ------------------------------------------------------------------ receive
    def _ping_loop(self):
        while not self.closed:
            self.send({"t": "ping", "ts": time.time()})
            time.sleep(2)

    def _recv_loop(self):
        while not self.closed:
            kind, payload = self.conn.recv()
            if kind == b"H":
                self._apply_h264_frame(payload)
            elif kind == b"F":
                self._apply_frame(payload)
            elif kind == b"D":
                self._download_chunk(payload)
            elif kind == b"J":
                self._handle(json.loads(payload.decode("utf-8")))
        raise ConnectionClosed("Сеанс завершён")

    def start_recording(self, path):
        if not HAS_CV2:
            raise RuntimeError("OpenCV недоступен для записи видео")
        with self.rec_lock:
            self.rec_path = path
            self.rec_started_at = time.time()
            self.rec_size = None
            if self.rec_writer is not None:
                self.rec_writer.release()
                self.rec_writer = None

    def stop_recording(self):
        with self.rec_lock:
            path = self.rec_path
            if self.rec_writer is not None:
                try:
                    self.rec_writer.release()
                except Exception:
                    pass
                self.rec_writer = None
            self.rec_path = ""
            self.rec_size = None
            return path

    def _record_rgb(self, rgb):
        if not self.rec_path or not HAS_CV2:
            return
        with self.rec_lock:
            if not self.rec_path:
                return
            fh, fw = rgb.shape[:2]
            if self.rec_writer is None or self.rec_size != (fw, fh):
                if self.rec_writer is not None:
                    self.rec_writer.release()
                fourcc = cv2.VideoWriter_fourcc(*"mp4v")
                self.rec_writer = cv2.VideoWriter(self.rec_path, fourcc, 30.0, (fw, fh))
                self.rec_size = (fw, fh)
            self.rec_writer.write(rgb[:, :, ::-1])

    def _apply_h264_frame(self, payload):
        if self.h264_dec is None:
            return
        seq, fw, fh, cx, cy, rgb = self.h264_dec.decode(payload)
        self.send({"t": "ack", "seq": seq})
        if rgb is not None:
            with self.img_lock:
                self.cv_frame = rgb
                if self.use_gl:
                    self.img_dirty = True
            self._record_rgb(rgb)
            if not self.use_gl:
                ts = self.target_size
                if ts and ts != (fw, fh) and HAS_CV2:
                    resized = cv2.resize(rgb, ts, interpolation=cv2.INTER_LINEAR)
                    scaled_pil = Image.fromarray(resized)
                    with self.img_lock:
                        self.scaled_image = scaled_pil
                        self.scaled_size = ts
                        self.img_dirty = True
                else:
                    pil_full = Image.fromarray(rgb)
                    with self.img_lock:
                        self.scaled_image = pil_full
                        self.scaled_size = (fw, fh)
                        self.img_dirty = True
            self.frames += 1
        if (cx, cy) != self.cursor:
            with self.img_lock:
                self.cursor = (cx, cy)
                self.cursor_dirty = True

    def _decode_cv_tile(self, item):
        x, y, w, h, data = item
        arr = np.frombuffer(data, dtype=np.uint8)
        bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if bgr is None:
            return None
        return x, y, bgr[:, :, ::-1]

    def _apply_frame(self, payload):
        seq, fw, fh, cx, cy, tiles = decode_frame(payload)
        if HAS_CV2 and tiles:
            decoded = list(self._dec_pool.map(self._decode_cv_tile, tiles)) if len(tiles) > 1 else [self._decode_cv_tile(tiles[0])]
            with self.img_lock:
                if self.cv_frame is None or self.cv_frame.shape[:2] != (fh, fw):
                    self.cv_frame = np.zeros((fh, fw, 3), dtype=np.uint8)
                    self.scaled_image = None
                    self.scaled_size = None
                for item in decoded:
                    if item is not None:
                        tx, ty, rgb = item
                        th, tw = rgb.shape[:2]
                        self.cv_frame[ty:ty + th, tx:tx + tw] = rgb
            self.send({"t": "ack", "seq": seq})
            if self.use_gl:
                with self.img_lock:
                    self.img_dirty = True
            else:
                ts = self.target_size
                if ts and ts != (fw, fh):
                    resized = cv2.resize(self.cv_frame, ts, interpolation=cv2.INTER_LINEAR)
                    scaled_pil = Image.fromarray(resized)
                    with self.img_lock:
                        self.scaled_image = scaled_pil
                        self.scaled_size = ts
                        self.img_dirty = True
                else:
                    pil_full = Image.fromarray(self.cv_frame.copy())
                    with self.img_lock:
                        self.scaled_image = pil_full
                        self.scaled_size = (fw, fh)
                        self.img_dirty = True
        else:
            with self.img_lock:
                if self.image is None or self.image.size != (fw, fh):
                    self.image = Image.new("RGB", (fw, fh), (0, 0, 0))
                    self.scaled_image = None
                    self.scaled_size = None
                for (x, y, w, h, data) in tiles:
                    try:
                        tile = Image.open(io.BytesIO(data))
                        tile.load()
                        self.image.paste(tile, (x, y))
                    except Exception:
                        pass
            self.send({"t": "ack", "seq": seq})
            if tiles:
                ts = self.target_size
                if ts and ts != (fw, fh):
                    scaled = self.image.resize(ts, Image.BILINEAR)
                    with self.img_lock:
                        self.scaled_image = scaled
                        self.scaled_size = ts
                        self.img_dirty = True
                else:
                    with self.img_lock:
                        self.scaled_image = None
                        self.scaled_size = None
                        self.img_dirty = True
        if (cx, cy) != self.cursor:
            with self.img_lock:
                self.cursor = (cx, cy)
                self.cursor_dirty = True
        self.frames += 1 if tiles else 0

    def _handle(self, m):
        t = m.get("t")
        if t == "pong":
            self.rtt = (time.time() - float(m.get("ts", time.time()))) * 1000
            self.send({"t": "rtt_report", "rtt": round(self.rtt, 1)})
        elif t == "codec_info":
            self.encoder_name = str(m.get("encoder", ""))
        elif t == "clip":
            self.app.ui(self.app.set_clipboard_from_remote, str(m.get("text", "")))
        elif t == "chat":
            self.app.ui(lambda: self.window and self.window.chat.receive(self.remote_name, m.get("text", "")))
        elif t == "perms":
            self.perms = m.get("perms", {})
            self.app.ui(lambda: self.window and self.window.on_perms())
        elif t == "bye":
            self.closed = True
            reason = m.get("reason") or "Удалённый пользователь завершил сеанс"
            self.app.ui(lambda: self.window and self.window.on_closed(reason))
        elif t == "control_state":
            self.app.ui(lambda: self.window and self.window.set_host_active(bool(m.get("host_active"))))
        elif t == "hover_protected":
            self.app.ui(lambda: self.window and self.window.set_hover_protected(bool(m.get("state"))))
        elif t == "protected_notice":
            self.app.ui(lambda: self.window and self.window.show_toast(m.get("msg", "Настройки защищены")))
        elif t == "grant_trust":
            tok = m.get("token")
            if tok:
                self.cfg.save_trust_token([self.target, self.remote_id, m.get("id", "")], tok)
                self.app.ui(self.app.refresh_recent)
                self.app.ui(self.app._update_trust_hint)
                self.app.ui(lambda: self.window and self.window.show_toast("⚡ Автоподключение без кода разрешено"))
        elif t == "revoke_trust":
            self.cfg.remove_trust_token([self.target, self.remote_id, m.get("id", "")])
            self.app.ui(self.app.refresh_recent)
            self.app.ui(self.app._update_trust_hint)
            self.app.ui(lambda: self.window and self.window.show_toast("Автоподключение отключено удалённым ПК"))
        elif t in ("ls_result", "fs_error", "fs_ok", "file_begin", "file_end", "file_error",
                   "put_ready", "put_done"):
            self._file_msg(m)

    # ------------------------------------------------------------------ files
    def _file_msg(self, m):
        t = m.get("t")
        if t == "file_begin":
            d = self.downloads.get(m["tid"])
            if d:
                d["size"] = m.get("size", 0)
        elif t == "file_end":
            d = self.downloads.pop(m["tid"], None)
            if d:
                d["file"].close()
                self.app.ui(lambda: self.file_manager and self.file_manager.transfer_done(d["path"], True))
        elif t == "file_error":
            d = self.downloads.pop(m.get("tid"), None)
            if d:
                d["file"].close()
                try:
                    os.remove(d["path"])
                except OSError:
                    pass
            u = self.uploads.pop(m.get("tid"), None)
            if u:
                u["ready"].set()
            self.app.ui(lambda: self.file_manager and self.file_manager.error(m.get("msg", "Ошибка")))
        elif t == "put_ready":
            u = self.uploads.get(m["tid"])
            if u:
                u["ready"].set()
        elif t == "put_done":
            self.uploads.pop(m["tid"], None)
            self.app.ui(lambda: self.file_manager and self.file_manager.transfer_done(m.get("path", ""), False))
        else:
            self.app.ui(lambda: self.file_manager and self.file_manager.on_message(m))

    def download(self, remote_path, local_dir, is_dir=False):
        tid = secrets.token_hex(8)
        name = _remote_basename(remote_path)
        if is_dir and not name.lower().endswith(".zip"):
            name += ".zip"
        try:
            os.makedirs(local_dir, exist_ok=True)
            path = os.path.join(local_dir, name)
            base, ext = os.path.splitext(path)
            n = 1
            while os.path.exists(path):
                path = f"{base} ({n}){ext}"
                n += 1
            fh = open(path, "wb")
        except OSError as e:
            self.app.ui(lambda msg=f"Не удалось создать файл: {e}": self.file_manager and self.file_manager.error(msg))
            return False
        self.downloads[tid] = {"file": fh, "path": path, "size": 0, "done": 0, "last_ui": 0.0}
        self.send({"t": "get", "path": remote_path, "tid": tid})
        return True

    def _download_chunk(self, payload):
        tid = payload[:16].rstrip(b"\0").decode()
        d = self.downloads.get(tid)
        if d:
            try:
                d["file"].write(payload[16:])
            except OSError as e:
                self.app.ui(lambda msg=f"Ошибка записи: {e}": self.file_manager and self.file_manager.error(msg))
                return
            d["done"] += len(payload) - 16
            now = time.time()
            if now - d["last_ui"] >= 0.1 or (d["size"] and d["done"] >= d["size"]):
                d["last_ui"] = now
                fn = os.path.basename(d["path"])
                done, size = d["done"], d["size"]
                self.app.ui(lambda fn=fn, done=done, size=size:
                            self.file_manager and self.file_manager.progress(fn, done, size))

    def upload(self, local_path, remote_dir):
        threading.Thread(target=self._upload, args=(local_path, remote_dir), daemon=True).start()

    def _upload(self, local_path, remote_dir):
        tid = secrets.token_hex(8)
        ready = threading.Event()
        self.uploads[tid] = {"ready": ready}
        size = os.path.getsize(local_path)
        name = os.path.basename(local_path)
        self.send({"t": "put_begin", "tid": tid, "name": name, "dir": remote_dir, "size": size})
        if not ready.wait(30) or tid not in self.uploads:
            return
        tid_b = tid.encode().ljust(16, b"\0")
        done = 0
        last = 0
        try:
            with open(local_path, "rb") as f:
                while not self.closed:
                    chunk = f.read(64 * 1024)
                    if not chunk:
                        break
                    self.conn.send(b"D", tid_b + chunk)
                    done += len(chunk)
                    if time.time() - last > 0.1:
                        last = time.time()
                        self.app.ui(lambda d=done: self.file_manager and self.file_manager.progress(name, d, size))
            self.send({"t": "put_end", "tid": tid})
        except Exception as e:
            self.app.ui(lambda: self.file_manager and self.file_manager.error(str(e)))


# ====================================================================== dialogs / windows
class ConnectDialog:
    def __init__(self, root, session):
        self.session = session
        self.win = tk.Toplevel(root)
        self.win.title("Подключение")
        self.win.configure(bg=PANEL)
        self.win.resizable(False, False)
        self.win.transient(root)
        center(self.win, 440, 190, root)
        ttk.Label(self.win, text=f"Подключение к {session.target}", style="Title.TLabel").pack(
            pady=(18, 6), padx=16, anchor="w")
        self.label = ttk.Label(self.win, text="...", style="Muted.TLabel", justify="left", wraplength=400)
        self.label.pack(padx=16, anchor="w", fill="x")
        self.pb = ttk.Progressbar(self.win, mode="indeterminate")
        self.pb.pack(fill="x", padx=16, pady=12)
        self.pb.start(12)
        ttk.Button(self.win, text="Отмена", command=self._cancel).pack(pady=(0, 12))
        self.win.protocol("WM_DELETE_WINDOW", self._cancel)

    def set_text(self, text):
        try:
            self.label.configure(text=text)
        except tk.TclError:
            pass

    def _cancel(self):
        self.session.cancel()
        self.close()

    def close(self):
        try:
            self.win.destroy()
        except tk.TclError:
            pass


class ViewerWindow:
    def __init__(self, app, session):
        self.app = app
        self.s = session
        self.root = app.root
        self.win = tk.Toplevel(self.root)
        self.win.title(f"{session.remote_name} ({session.target}) — RemoteDesk")
        self.win.configure(bg="black")
        self.win.geometry("1280x800")
        try:
            self.win.state("zoomed")
        except tk.TclError:
            pass
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.fit = tk.BooleanVar(value=True)
        self.view_only = tk.BooleanVar(value=False)
        self.clip_sync = tk.BooleanVar(value=True)
        self.show_cursor = tk.BooleanVar(value=False)
        self.capture_sys_keys = tk.BooleanVar(value=True)
        self._view_only_flag = False
        self._capture_sys_keys_flag = True
        self.draw_mode = False
        self.draw_color = "#ff3b30"
        self._draw_colors = ("#ff3b30", "#00e676", "#ffd60a", "#0a84ff")
        self._draw_last = None
        self.privacy_on = False
        self.recording = False
        self._win_hwnd = None
        self.key_hook = None
        self.fullscreen = False
        self.host_active = False
        self.hover_protected = False
        self.zoom_level = 1.0
        self.photo = None
        self.photo_size = None
        self.img_item = None
        self.scale = 1.0
        self.offset = (0, 0)
        self.last_move = 0.0
        self.pending_move = None
        self.pressed = set()
        self.ended = False
        self._last_stats = (time.time(), 0, 0)
        self._build()
        self.chat = ChatWindow(self.root, f"Чат — {session.remote_name}", lambda t: self.s.send(
            {"t": "chat", "text": t}), app.cfg["name"])
        self.chat.hide()
        self.chat.system(f"Защищённый сеанс. Код безопасности: {session.conn.fingerprint}")
        self.on_perms()
        self._update_canvas_cursor()
        self._render_loop()
        self._stats_loop()
        self.canvas.focus_set()
        self.win.after(100, self.canvas.focus_force)
        if winapi.IS_WIN:
            self.win.after(50, self._start_key_hook)

    # ------------------------------------------------------------------ layout
    def _build(self):
        bar = ttk.Frame(self.win, style="Panel.TFrame")
        bar.pack(side="top", fill="x")
        self.toolbar = bar

        def btn(text, cmd):
            b = ttk.Button(bar, text=text, style="Tool.TButton", command=cmd, takefocus=False)
            b.pack(side="left", padx=1, pady=2)
            return b

        btn("✖ Отключить", self.close)
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=4)
        ttk.Label(bar, text="Монитор:", style="Panel.TLabel").pack(side="left", padx=(4, 2))
        mons = [f"{m['index']}: {m['width']}x{m['height']}" for m in self.s.monitors] or ["1"]
        self.mon_var = tk.StringVar(value=mons[0])
        cb = ttk.Combobox(bar, values=mons, textvariable=self.mon_var, state="readonly", width=14,
                          takefocus=False)
        cb.pack(side="left", padx=2)
        cb.bind("<<ComboboxSelected>>", self._on_monitor)
        ttk.Label(bar, text="Качество:", style="Panel.TLabel").pack(side="left", padx=(8, 2))
        self.q_var = tk.StringVar(value=QUALITY_NAMES.get(self.app.cfg["quality"], "Баланс"))
        qcb = ttk.Combobox(bar, values=list(QUALITY_NAMES.values()), textvariable=self.q_var,
                           state="readonly", width=15, takefocus=False)
        qcb.pack(side="left", padx=2)
        qcb.bind("<<ComboboxSelected>>", self._on_quality)
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=4)

        actions = tk.Menu(self.win, tearoff=0, bg=PANEL, fg=FG, activebackground=ACCENT)
        for label, name in (("Ctrl+Shift+Esc (Диспетчер задач)", "ctrl_shift_esc"),
                            ("Alt+Tab", "alt_tab"), ("Win (Пуск)", "win"), ("Win+R (Выполнить)", "win_r"),
                            ("Win+D (Рабочий стол)", "win_d"), ("Win+E (Проводник)", "win_e"),
                            ("Alt+F4", "alt_f4"), ("Print Screen", "prtsc")):
            actions.add_command(label=label, command=lambda n=name: self.s.send({"t": "combo", "name": n}))
        actions.add_separator()
        actions.add_command(label="Заблокировать удалённый ПК (Win+L)",
                            command=lambda: self.s.send({"t": "combo", "name": "lock"}))
        mb = ttk.Menubutton(bar, text="⌨ Действия", menu=actions, takefocus=False)
        mb.pack(side="left", padx=2)

        view = tk.Menu(self.win, tearoff=0, bg=PANEL, fg=FG, activebackground=ACCENT,
                       selectcolor=FG)
        view.add_checkbutton(label="Масштабировать под окно", variable=self.fit, command=self._force_redraw)
        view.add_checkbutton(label="Рисовать дополнительный курсор", variable=self.show_cursor,
                             command=self._force_redraw)
        view.add_checkbutton(label="Только просмотр (без управления)", variable=self.view_only,
                             command=self._sync_flags)
        view.add_checkbutton(label="Перехватывать системные клавиши (Win, Alt+Tab)",
                             variable=self.capture_sys_keys, command=self._sync_flags)
        view.add_checkbutton(label="Синхронизация буфера обмена", variable=self.clip_sync)
        view.add_separator()
        view.add_command(label="Полный экран (F11)", command=self.toggle_fullscreen)
        view.add_command(label="Обновить экран", command=lambda: self.s.send({"t": "refresh"}))
        vb = ttk.Menubutton(bar, text="🖥 Вид", menu=view, takefocus=False)
        vb.pack(side="left", padx=2)

        self.files_btn = btn("📁 Файлы", self.open_files)
        btn("💬 Чат", lambda: self.chat.show())
        btn("📷 Снимок", self.screenshot)
        self.draw_btn = btn("✏ Рисовать", self.toggle_draw_mode)
        btn("🧹", self.clear_drawings)
        self.priv_btn = btn("🕶 Приватность", self.toggle_privacy)
        self.rec_btn = btn("⏺ Запись", self.toggle_recording)
        btn("⛶ Полный экран", self.toggle_fullscreen)

        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=4)
        self.mode_label = ttk.Label(bar, text="⚡ Полный контроль", style="Panel.TLabel", foreground="#8ab4ff")
        self.mode_label.pack(side="left", padx=4)
        self.prot_label = ttk.Label(bar, text="", style="Panel.TLabel")
        self.prot_label.pack(side="left", padx=4)

        self.stats = ttk.Label(bar, text="", style="Muted.TLabel")
        self.stats.pack(side="right", padx=8)
        self.perm_label = ttk.Label(bar, text="", style="Muted.TLabel")
        self.perm_label.pack(side="right", padx=8)

        wrap = tk.Frame(self.win, bg="black")
        wrap.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(wrap, bg="black", highlightthickness=0, cursor="arrow", takefocus=True)
        self.gl_frame = tk.Frame(wrap, bg="black", highlightthickness=0, cursor="arrow", takefocus=True)
        self.hbar = ttk.Scrollbar(wrap, orient="horizontal", command=self.canvas.xview)
        self.vbar = ttk.Scrollbar(wrap, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(xscrollcommand=self.hbar.set, yscrollcommand=self.vbar.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)
        self.wrap = wrap
        self.gl_view = GLVideoView(self.gl_frame) if (HAS_GL and self.app.cfg["hw_accel"]) else None
        self._gl_active = False

        for w in (self.canvas, self.gl_frame):
            w.bind("<Motion>", self._on_motion)
            for n, name in ((1, "left"), (2, "middle"), (3, "right")):
                w.bind(f"<ButtonPress-{n}>", lambda e, b=name: self._on_button(e, b, True))
                w.bind(f"<ButtonRelease-{n}>", lambda e, b=name: self._on_button(e, b, False))
            w.bind("<MouseWheel>", self._on_wheel)
            w.bind("<Shift-MouseWheel>", lambda e: self._on_wheel(e, True))
            w.bind("<Configure>", lambda e: self._force_redraw())
        self.gl_frame.bind("<Expose>", lambda e: self._force_redraw())
        self.win.bind("<KeyPress>", self._on_key_down)
        self.win.bind("<KeyRelease>", self._on_key_up)
        self.win.bind("<FocusOut>", self._on_focus_out)

    def _set_gl_active(self, active):
        if active == self._gl_active:
            return
        self._gl_active = active
        self.s.use_gl = active
        if active:
            self.canvas.grid_remove()
            self.hbar.grid_remove()
            self.vbar.grid_remove()
            self.gl_frame.grid(row=0, column=0, sticky="nsew")
            self.gl_frame.focus_set()
        else:
            self.gl_frame.grid_remove()
            self.canvas.grid(row=0, column=0, sticky="nsew")
            self.canvas.focus_set()
        if hasattr(self, "hud_label") and self.hud_label.winfo_ismapped():
            self.hud_label.lift()

    # ------------------------------------------------------------------ toolbar actions
    def _on_monitor(self, _e=None):
        idx = int(self.mon_var.get().split(":")[0])
        self.s.send({"t": "settings", "monitor": idx})
        self.canvas.focus_set()

    def _on_quality(self, _e=None):
        rev = {v: k for k, v in QUALITY_NAMES.items()}
        q = rev.get(self.q_var.get(), "balanced")
        self.app.cfg["quality"] = q
        self.app.cfg.save()
        self.s.send({"t": "settings", "quality": q})
        self.canvas.focus_set()

    def set_host_active(self, active):
        self.host_active = active
        self._update_canvas_cursor()
        if active:
            self.mode_label.configure(text="📍 Режим указки (хост активен)", foreground="#00e676")
            self._show_hud("🟢 Локальный пользователь двигает мышь.\nВключен режим указки — кликните, чтобы показать круг.")
        else:
            self.mode_label.configure(text="⚡ Полный контроль", foreground="#8ab4ff")
            self._hide_hud()

    def set_hover_protected(self, state):
        self.hover_protected = state
        if state:
            self.prot_label.configure(text="🛡 Окно хоста защищено", foreground="#f59e0b")
        else:
            self.prot_label.configure(text="")

    def show_toast(self, msg, timeout=2500):
        self._show_hud(f"🛡 {msg}", timeout=timeout)

    def _show_hud(self, text, timeout=0):
        if not hasattr(self, "hud_label"):
            self.hud_label = tk.Label(self.wrap, text="", bg="#1e1f24", fg="white",
                                      font=("Segoe UI", 10, "bold"), padx=14, pady=8,
                                      relief="flat", bd=1, highlightthickness=1,
                                      highlightbackground="#00e676")
        self.hud_label.configure(text=text)
        self.hud_label.place(relx=0.5, y=20, anchor="n")
        self.hud_label.lift()
        if timeout > 0:
            self.win.after(timeout, self._hide_hud)

    def _hide_hud(self):
        if hasattr(self, "hud_label"):
            self.hud_label.place_forget()

    def on_perms(self):
        p = self.s.perms
        parts = []
        if not p.get("control"):
            parts.append("управление запрещено")
        if not p.get("files"):
            parts.append("файлы запрещены")
        if not p.get("clipboard"):
            parts.append("буфер запрещён")
        self.perm_label.configure(text=("⚠ " + ", ".join(parts)) if parts else "🔒 Полный доступ")
        self.files_btn.state(["!disabled"] if p.get("files") else ["disabled"])
        self._update_canvas_cursor()

    def toggle_fullscreen(self):
        self.fullscreen = not self.fullscreen
        self.win.attributes("-fullscreen", self.fullscreen)
        if self.fullscreen:
            self.toolbar.pack_forget()
            self._show_fs_hint()
        else:
            self.toolbar.pack(side="top", fill="x", before=self.wrap)
        self._force_redraw()

    def _show_fs_hint(self):
        hint = tk.Label(self.win, text="Полноэкранный режим — F11 для выхода", bg=PANEL, fg=FG,
                        font=("Segoe UI", 11), padx=14, pady=6)
        hint.place(relx=0.5, y=10, anchor="n")
        self.win.after(2500, hint.destroy)

    def toggle_draw_mode(self):
        if self.draw_mode:
            idx = (self._draw_colors.index(self.draw_color) + 1) % len(self._draw_colors)
            if idx == 0:
                self.draw_mode = False
                self._draw_last = None
                self.draw_btn.configure(text="✏ Рисовать")
                self._hide_hud()
            else:
                self.draw_color = self._draw_colors[idx]
                self._show_hud(f"✏ Режим рисования (цвет {idx + 1}/4). ПКМ — очистить.", timeout=2000)
        else:
            self.draw_mode = True
            self.draw_btn.configure(text="✏ Рисование: ВКЛ")
            self._show_hud("✏ Режим рисования включён. Рисуйте ЛКМ, повторное нажатие меняет цвет.", timeout=2500)
        self._update_canvas_cursor()

    def clear_drawings(self):
        self.s.send({"t": "draw_clear"})
        self.show_toast("Рисунки очищены", timeout=1500)

    def toggle_privacy(self):
        if not self.s.perms.get("system"):
            self.show_toast("Нет разрешения на управление системой")
            return
        self.privacy_on = not self.privacy_on
        self.s.send({"t": "privacy", "enabled": self.privacy_on})
        self.priv_btn.configure(text="🕶 Приватность: ВКЛ" if self.privacy_on else "🕶 Приватность")
        self.show_toast("Чёрный экран на удалённом ПК включён" if self.privacy_on else "Экран на удалённом ПК восстановлен")

    def toggle_recording(self):
        if not self.recording:
            if not HAS_CV2:
                messagebox.showerror("Запись", "Модуль OpenCV не найден.", parent=self.win)
                return
            out_dir = self.app.cfg["download_dir"] if os.path.isdir(self.app.cfg["download_dir"]) else os.path.expanduser("~")
            path = os.path.join(out_dir, time.strftime("RemoteDesk_%Y%m%d_%H%M%S.mp4"))
            try:
                self.s.start_recording(path)
                self.recording = True
                self.rec_btn.configure(text="⏹ Стоп 00:00")
                self.show_toast(f"Запись сеанса начата: {os.path.basename(path)}")
            except Exception as e:
                messagebox.showerror("Запись", str(e), parent=self.win)
        else:
            saved = self.s.stop_recording()
            self.recording = False
            self.rec_btn.configure(text="⏺ Запись")
            if saved:
                self.show_toast(f"Видео сохранено: {saved}", timeout=3500)

    def _update_canvas_cursor(self):
        if self.draw_mode:
            cur = "pencil"
        elif self.host_active:
            cur = "crosshair"
        elif self._can_control() and self.s.native_cursor:
            cur = "none"
        else:
            cur = "arrow"
        try:
            self.canvas.configure(cursor=cur)
            self.gl_frame.configure(cursor=cur)
        except tk.TclError:
            pass

    def _sync_flags(self):
        self._view_only_flag = bool(self.view_only.get())
        self._capture_sys_keys_flag = bool(self.capture_sys_keys.get())
        self._update_canvas_cursor()

    def _start_key_hook(self):
        try:
            self._win_hwnd = winapi.user32.GetParent(self.win.winfo_id()) or self.win.winfo_id()
            self.key_hook = winapi.GlobalKeyHook(
                lambda: self._win_hwnd,
                lambda: self.s.perms.get("control") and not self._view_only_flag and not self.ended and self._capture_sys_keys_flag,
                self._on_hook_key,
            )
            self.key_hook.start()
        except Exception:
            self.key_hook = None

    def _on_hook_key(self, vk, scan, ext, down):
        if down:
            self.pressed.add(vk)
        else:
            self.pressed.discard(vk)
        self.s.send({"t": "key", "vk": vk, "scan": scan, "ext": ext, "down": down})

    def screenshot(self):
        with self.s.img_lock:
            if self.s.cv_frame is not None:
                img = Image.fromarray(self.s.cv_frame)
            elif self.s.image is not None:
                img = self.s.image.copy()
            else:
                img = None
        if img is None:
            return
        path = filedialog.asksaveasfilename(parent=self.win, defaultextension=".png",
                                            initialfile=time.strftime("remote_%Y%m%d_%H%M%S.png"),
                                            filetypes=[("PNG", "*.png"), ("JPEG", "*.jpg")])
        if path:
            img.save(path)

    def open_files(self):
        if not self.s.perms.get("files"):
            return
        if self.s.file_manager and self.s.file_manager.alive():
            self.s.file_manager.win.lift()
            return
        self.s.file_manager = FileManager(self.app, self.s)

    # ------------------------------------------------------------------ rendering
    def _force_redraw(self):
        self.s.img_dirty = True
        self.s.cursor_dirty = True

    def _render_loop(self):
        if self.ended:
            return
        try:
            if self.s.img_dirty:
                self._render()
            elif self.s.cursor_dirty:
                self._render_cursor_only()
        except tk.TclError:
            return
        self.win.after(4, self._render_loop)

    def _render_cursor_only(self):
        self.s.cursor_dirty = False
        cx, cy = self.s.cursor
        ox, oy = self.offset
        dw, dh = getattr(self, "disp_size", (1, 1))
        self.canvas.delete("cursor")
        if self.show_cursor.get() and cx >= 0:
            x, y = ox + cx * dw, oy + cy * dh
            pts = [x, y, x, y + 17, x + 4, y + 13, x + 7, y + 20, x + 10, y + 19, x + 7, y + 12, x + 12, y + 12]
            self.canvas.create_polygon(pts, fill="white", outline="black", width=1, tags="cursor")

    def _render(self):
        want_gl = bool(
            self.gl_view is not None
            and self.fit.get()
            and self.zoom_level == 1.0
            and not self.show_cursor.get()
        )
        if want_gl:
            with self.s.img_lock:
                rgb_ref = self.s.cv_frame
                if rgb_ref is not None:
                    fh, fw = rgb_ref.shape[:2]
                    self.s.img_dirty = False
            if rgb_ref is not None:
                self._set_gl_active(True)
                cw = max(1, self.gl_frame.winfo_width())
                ch = max(1, self.gl_frame.winfo_height())
                scale = min(cw / fw, ch / fh)
                dw, dh = max(1, int(fw * scale)), max(1, int(fh * scale))
                ox, oy = (cw - dw) // 2, (ch - dh) // 2
                self.scale = scale
                self.offset = (ox, oy)
                self.disp_size = (dw, dh)
                if self.gl_view.render(rgb_ref, cw, ch, ox, oy, dw, dh):
                    return
                # OpenGL init/render failed -> fallback to Tkinter Canvas
                self.gl_view.destroy()
                self.gl_view = None
                self._set_gl_active(False)

        self._set_gl_active(False)
        cw, ch = max(1, self.canvas.winfo_width()), max(1, self.canvas.winfo_height())
        with self.s.img_lock:
            if self.s.cv_frame is not None:
                fh, fw = self.s.cv_frame.shape[:2]
                img = None
            elif self.s.image is not None:
                img = self.s.image
                fw, fh = img.size
            else:
                return
            self.s.img_dirty = False
            if self.fit.get() and self.zoom_level == 1.0:
                scale = min(cw / fw, ch / fh)
            else:
                scale = (min(cw / fw, ch / fh) * self.zoom_level) if self.zoom_level > 1.0 else 1.0
            dw, dh = max(1, int(fw * scale)), max(1, int(fh * scale))
            self.s.target_size = (dw, dh)
            if self.s.scaled_image is not None and self.s.scaled_size == (dw, dh):
                shown = self.s.scaled_image
            elif img is not None:
                shown = img.copy() if (dw, dh) == (fw, fh) else img.resize((dw, dh), Image.BILINEAR)
            else:
                resized = cv2.resize(self.s.cv_frame, (dw, dh), interpolation=cv2.INTER_LINEAR) if (dw, dh) != (fw, fh) else self.s.cv_frame
                shown = Image.fromarray(resized)
        if self.fit.get() and self.zoom_level == 1.0:
            ox, oy = (cw - dw) // 2, (ch - dh) // 2
            self.hbar.grid_remove()
            self.vbar.grid_remove()
            self.canvas.configure(scrollregion=(0, 0, cw, ch))
            self.canvas.xview_moveto(0)
            self.canvas.yview_moveto(0)
        else:
            ox, oy = max(0, (cw - dw) // 2), max(0, (ch - dh) // 2)
            self.canvas.configure(scrollregion=(0, 0, max(cw, dw), max(ch, dh)))
            (self.hbar.grid(row=1, column=0, sticky="ew") if dw > cw else self.hbar.grid_remove())
            (self.vbar.grid(row=0, column=1, sticky="ns") if dh > ch else self.vbar.grid_remove())
        self.scale = scale
        self.offset = (ox, oy)
        self.disp_size = (dw, dh)
        if self.photo is not None and self.photo_size == (dw, dh):
            self.photo.paste(shown)
        else:
            self.photo = ImageTk.PhotoImage(shown)
            self.photo_size = (dw, dh)
            self.canvas.delete("all")
            self.img_item = self.canvas.create_image(ox, oy, anchor="nw", image=self.photo)
        self.canvas.coords(self.img_item, ox, oy)
        self._render_cursor_only()

    def _stats_loop(self):
        if self.ended:
            return
        now = time.time()
        t0, f0, b0 = self._last_stats
        dt = max(0.001, now - t0)
        conn = self.s.conn
        recv = conn.bytes_recv if conn else 0
        fps = (self.s.frames - f0) / dt
        kbps = (recv - b0) / dt / 1024
        rtt_val = self.s.rtt
        rtt_str = f"{rtt_val:.0f} мс" if rtt_val is not None else "—"
        codec_str = "H.264" if self.s.codec == "h264" else "JPEG"
        if self.s.encoder_name:
            codec_str = f"{codec_str} ({self.s.encoder_name})"
        ren_str = "OpenGL" if self._gl_active else "Canvas"
        if self.recording and self.s.rec_started_at:
            el = int(time.time() - self.s.rec_started_at)
            try:
                self.rec_btn.configure(text=f"⏹ Стоп {el // 60:02d}:{el % 60:02d}")
            except tk.TclError:
                pass
        try:
            self.stats.configure(text=f"{codec_str} • {ren_str}  {fps:4.1f} к/с   {kbps:6.0f} КБ/с   пинг {rtt_str}")
        except tk.TclError:
            return
        self._last_stats = (now, self.s.frames, recv)
        self.win.after(1000, self._stats_loop)

    # ------------------------------------------------------------------ input
    def _can_control(self):
        return self.s.perms.get("control") and not self.view_only.get() and not self.ended

    def _norm(self, e):
        if self._gl_active:
            x = e.x - self.offset[0]
            y = e.y - self.offset[1]
        else:
            x = self.canvas.canvasx(e.x) - self.offset[0]
            y = self.canvas.canvasy(e.y) - self.offset[1]
        dw, dh = getattr(self, "disp_size", (1, 1))
        return min(max(x / dw, 0.0), 1.0), min(max(y / dh, 0.0), 1.0)

    def _on_motion(self, e):
        if not self._can_control():
            return
        nx, ny = self._norm(e)
        if self.draw_mode and (getattr(e, "state", 0) & 0x0100):  # Left button held
            if self._draw_last is not None:
                self.s.send({"t": "draw", "x0": self._draw_last[0], "y0": self._draw_last[1],
                             "x1": nx, "y1": ny, "color": self.draw_color})
            self._draw_last = (nx, ny)
            return
        now = time.time()
        if now - self.last_move >= 0.006:
            self.last_move = now
            self.s.send({"t": "mouse_move", "x": nx, "y": ny})
            self.pending_move = None
        else:
            if self.pending_move is None:
                self.win.after(6, self._flush_move)
            self.pending_move = (nx, ny)

    def _flush_move(self):
        if self.pending_move and self._can_control():
            nx, ny = self.pending_move
            self.s.send({"t": "mouse_move", "x": nx, "y": ny})
            self.last_move = time.time()
        self.pending_move = None

    def _on_button(self, e, button, down):
        (self.gl_frame if self._gl_active else self.canvas).focus_set()
        if not self.s.perms.get("control") or self.view_only.get() or self.ended:
            return
        nx, ny = self._norm(e)
        if self.draw_mode:
            if button == "left":
                self._draw_last = (nx, ny) if down else None
            elif button == "right" and down:
                self.clear_drawings()
            return
        self.s.send({"t": "mouse_btn", "b": button, "down": down, "x": nx, "y": ny})

    def _on_wheel(self, e, horizontal=False):
        if getattr(e, "state", 0) & 0x0004:  # Ctrl key held -> Zoom
            delta = 0.2 if e.delta > 0 else -0.2
            new_zoom = max(1.0, min(3.0, round(self.zoom_level + delta, 1)))
            if new_zoom != self.zoom_level:
                self.zoom_level = new_zoom
                self.fit.set(self.zoom_level == 1.0)
                self.show_toast(f"Масштаб экрана: {int(self.zoom_level * 100)}%")
                self._force_redraw()
            return "break"
        if not self._can_control():
            return
        delta = e.delta if not horizontal else -e.delta
        self.s.send({"t": "wheel", "d": delta, "h": horizontal})

    def _vk(self, e):
        if sys.platform == "win32":
            if e.keysym in ("Shift_R", "Control_R", "Alt_R", "Shift_L", "Control_L", "Alt_L", "Win_L", "Win_R", "App"):
                return KEYSYM_VK[e.keysym]
            return e.keycode
        vk = KEYSYM_VK.get(e.keysym) or KEYSYM_VK.get(e.keysym.lower())
        if vk:
            return vk
        if getattr(e, "char", "") and len(e.char) == 1 and e.char.isascii() and e.char.isalnum():
            return ord(e.char.upper())
        return 0

    def _on_key_down(self, e):
        if e.keysym == "F11":
            self.toggle_fullscreen()
            return "break"
        if self.key_hook and self.key_hook.running and self._capture_sys_keys_flag:
            return "break"
        focused = self.win.focus_get()
        if isinstance(focused, (tk.Entry, ttk.Entry, tk.Text, ttk.Combobox)):
            return None
        if not self._can_control():
            return "break"
        vk = self._vk(e)
        if vk:
            self.pressed.add(vk)
            self.s.send({"t": "key", "vk": vk, "down": True})
        return "break"

    def _on_key_up(self, e):
        if e.keysym == "F11":
            return "break"
        if self.key_hook and self.key_hook.running and self._capture_sys_keys_flag:
            return "break"
        focused = self.win.focus_get()
        if isinstance(focused, (tk.Entry, ttk.Entry, tk.Text, ttk.Combobox)):
            return None
        vk = self._vk(e)
        if vk and vk in self.pressed:
            self.pressed.discard(vk)
            self.s.send({"t": "key", "vk": vk, "down": False})
        return "break"

    def _on_focus_out(self, _e=None):
        if self.pressed:
            for vk in list(self.pressed):
                self.s.send({"t": "key", "vk": vk, "down": False})
            self.pressed.clear()
        self.s.send({"t": "release_all"})

    # ------------------------------------------------------------------ teardown
    def on_closed(self, reason):
        if self.ended:
            return
        self.ended = True
        self.s.disconnect()
        try:
            messagebox.showinfo("Сеанс завершён", reason, parent=self.win)
        except tk.TclError:
            pass
        self._destroy()

    def close(self):
        if not self.ended:
            self.ended = True
            self.s.disconnect()
        self._destroy()

    def _destroy(self):
        if self.key_hook:
            self.key_hook.stop()
            self.key_hook = None
        if self.gl_view:
            self.gl_view.destroy()
            self.gl_view = None
        self.chat.destroy()
        if self.s.file_manager:
            self.s.file_manager.destroy()
        try:
            self.win.destroy()
        except tk.TclError:
            pass


class FileManager:
    """Two-pane file manager (local <-> remote)."""

    def __init__(self, app, session):
        self.app = app
        self.s = session
        self.win = tk.Toplevel(app.root)
        self.win.title(f"Файлы — {session.remote_name}")
        self.win.configure(bg=BG)
        center(self.win, 1000, 600)
        self.win.protocol("WM_DELETE_WINDOW", self.destroy)
        self.local_path = app.cfg["download_dir"] if os.path.isdir(app.cfg["download_dir"]) else os.path.expanduser("~")
        self.remote_path = ""
        self.remote_home = ""
        self.remote_entries = []

        body = ttk.Frame(self.win)
        body.pack(fill="both", expand=True, padx=8, pady=8)
        body.columnconfigure(0, weight=1)
        body.columnconfigure(2, weight=1)
        body.rowconfigure(1, weight=1)

        self.l_var = tk.StringVar(value=self.local_path)
        self.r_var = tk.StringVar(value="")
        self.l_tree = self._pane(body, 0, "Этот компьютер", self.l_var, self._local_go, self._local_up,
                                 self._local_open)
        mid = ttk.Frame(body)
        mid.grid(row=1, column=1, padx=6)
        ttk.Button(mid, text="Отправить →", style="Accent.TButton", command=self.upload).pack(pady=4, fill="x")
        ttk.Button(mid, text="← Скачать", style="Accent.TButton", command=self.download).pack(pady=4, fill="x")
        ttk.Button(mid, text="Новая папка (удал.)", command=self.remote_mkdir).pack(pady=(20, 4), fill="x")
        ttk.Button(mid, text="Удалить (удал.)", command=self.remote_delete).pack(pady=4, fill="x")
        self.r_tree = self._pane(body, 2, f"Удалённый: {session.remote_name}", self.r_var, self._remote_go,
                                 self._remote_up, self._remote_open, self._remote_go_home)

        bottom = ttk.Frame(self.win)
        bottom.pack(fill="x", padx=8, pady=(0, 8))
        self.status = ttk.Label(bottom, text="Готово", style="MutedBg.TLabel")
        self.status.pack(side="left")
        self.pb = ttk.Progressbar(bottom, length=300, maximum=100)
        self.pb.pack(side="right")
        self._list_local()
        self._remote_list("")

    def alive(self):
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def _pane(self, parent, col, title, var, go, up, open_fn, home_fn=None):
        ttk.Label(parent, text=title, style="TitleBg.TLabel").grid(row=0, column=col, sticky="w")
        frame = ttk.Frame(parent)
        frame.grid(row=1, column=col, sticky="nsew")
        frame.rowconfigure(1, weight=1)
        frame.columnconfigure(0, weight=1)
        top = ttk.Frame(frame)
        top.grid(row=0, column=0, columnspan=2, sticky="ew", pady=4)
        ttk.Button(top, text="↑", width=3, command=up).pack(side="left")
        if home_fn is not None:
            ttk.Button(top, text="🏠", width=3, command=home_fn).pack(side="left", padx=(2, 0))
        e = ttk.Entry(top, textvariable=var)
        e.pack(side="left", fill="x", expand=True, padx=4)
        e.bind("<Return>", lambda _e: go(var.get()))
        ttk.Button(top, text="⟳", width=3, command=lambda: go(var.get())).pack(side="left")
        tree = ttk.Treeview(frame, columns=("size", "mtime"), selectmode="extended")
        tree.heading("#0", text="Имя")
        tree.heading("size", text="Размер")
        tree.heading("mtime", text="Изменён")
        tree.column("#0", width=230)
        tree.column("size", width=80, anchor="e")
        tree.column("mtime", width=120)
        sb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.grid(row=1, column=0, sticky="nsew")
        sb.grid(row=1, column=1, sticky="ns")
        tree.bind("<Double-1>", lambda _e: open_fn())
        return tree

    @staticmethod
    def _fill(tree, entries):
        tree.delete(*tree.get_children())
        names = {}
        for idx, e in enumerate(sorted(entries, key=lambda x: (not x["dir"], x["name"].lower()))):
            iid = f"item_{idx}"
            names[iid] = e["name"]
            mt = time.strftime("%d.%m.%Y %H:%M", time.localtime(e["mtime"])) if e["mtime"] else ""
            tree.insert("", "end", iid=iid, text=("📁 " if e["dir"] else "📄 ") + e["name"],
                        values=("" if e["dir"] else human_size(e["size"]), mt), tags=("d" if e["dir"] else "f",))
        tree._entry_names = names

    @staticmethod
    def _entry_name(tree, iid):
        return getattr(tree, "_entry_names", {}).get(iid, iid)

    # ---- local
    def _list_local(self):
        entries = []
        try:
            with os.scandir(self.local_path) as it:
                for e in it:
                    try:
                        st = e.stat()
                        entries.append({"name": e.name, "dir": e.is_dir(), "size": st.st_size, "mtime": st.st_mtime})
                    except OSError:
                        pass
        except OSError as ex:
            self.error(str(ex))
        self.l_var.set(self.local_path)
        self._fill(self.l_tree, entries)

    def _local_go(self, path):
        if os.path.isdir(path):
            self.local_path = os.path.abspath(path)
            self._list_local()

    def _local_up(self):
        p = self.local_path.rstrip("\\/")
        parent = os.path.dirname(p)
        if parent and parent != self.local_path:
            if len(parent) == 2 and parent.endswith(":"):
                parent += "\\"
            elif not parent:
                parent = "/"
            self._local_go(parent)
        elif sys.platform != "win32" and p != "/":
            self._local_go("/")

    def _local_open(self):
        sel = self.l_tree.selection()
        if sel and "d" in self.l_tree.item(sel[0], "tags"):
            self._local_go(os.path.join(self.local_path, self._entry_name(self.l_tree, sel[0])))

    # ---- remote
    def _remote_list(self, path):
        self.s.send({"t": "ls", "path": path})

    def _remote_go(self, path):
        self._remote_list(path.strip())

    def _remote_go_home(self):
        if self.remote_home:
            self._remote_list(self.remote_home)
        else:
            self._remote_list("")

    def _remote_up(self):
        p = self.remote_path.rstrip("\\/")
        if not p or (len(p) == 2 and p[1] == ":") or p == "/":
            self._remote_list("")
            return
        parent = os.path.dirname(p)
        if len(parent) == 2 and parent.endswith(":"):
            parent += "\\"
        elif not parent:
            parent = "/"
        self._remote_list(parent)

    def _remote_join(self, name):
        if not self.remote_path:
            return name
        sep = "\\" if ("\\" in self.remote_path or ":" in self.remote_path) else "/"
        return self.remote_path.rstrip("\\/") + sep + name

    def _remote_open(self):
        sel = self.r_tree.selection()
        if sel and "d" in self.r_tree.item(sel[0], "tags"):
            self._remote_list(self._remote_join(self._entry_name(self.r_tree, sel[0])))

    def on_message(self, m):
        t = m.get("t")
        if t == "ls_result":
            self.remote_path = m.get("path", "")
            if m.get("home"):
                self.remote_home = m["home"]
            self.r_var.set(self.remote_path)
            self._fill(self.r_tree, m.get("entries", []))
        elif t == "fs_error":
            self.error(m.get("msg", "Ошибка"))
        elif t == "fs_ok":
            self._remote_list(self.remote_path)

    def remote_mkdir(self):
        if not self.remote_path:
            return
        from tkinter import simpledialog
        name = simpledialog.askstring("Новая папка", "Имя папки:", parent=self.win)
        if name:
            self.s.send({"t": "mkdir", "path": self._remote_join(name)})

    def remote_delete(self):
        sel = self.r_tree.selection()
        if not sel or not self.remote_path:
            return
        names = [self._entry_name(self.r_tree, iid) for iid in sel]
        if messagebox.askyesno("Удаление", f"Удалить на удалённом ПК: {', '.join(names)}?", parent=self.win):
            for name in names:
                self.s.send({"t": "delete", "path": self._remote_join(name)})

    # ---- transfers
    def upload(self):
        sel = [self._entry_name(self.l_tree, n) for n in self.l_tree.selection()
               if "f" in self.l_tree.item(n, "tags")]
        if not sel:
            files = filedialog.askopenfilenames(parent=self.win, title="Выберите файлы для отправки")
            sel = list(files)
        else:
            sel = [os.path.join(self.local_path, n) for n in sel]
        if not sel:
            return
        target = self.remote_path or None
        for p in sel:
            self.s.upload(p, target)
        self.status.configure(text=f"Отправка {len(sel)} файл(ов)...", foreground=MUTED)

    def download(self):
        sel = self.r_tree.selection()
        if not sel:
            self.error("Выберите файлы или папки в правой панели")
            return
        started = 0
        for iid in sel:
            name = self._entry_name(self.r_tree, iid)
            is_dir = "d" in self.r_tree.item(iid, "tags")
            if self.s.download(self._remote_join(name), self.local_path, is_dir=is_dir):
                started += 1
        if started:
            self.status.configure(text=f"Скачивание ({started})...", foreground=MUTED)

    def progress(self, name, done, total):
        if not self.alive():
            return
        pct = (done / total * 100) if total else 0
        self.pb["value"] = pct
        self.status.configure(text=f"{name}: {human_size(done)} / {human_size(total)}", foreground=MUTED)

    def transfer_done(self, path, downloaded):
        if not self.alive():
            return
        self.pb["value"] = 100
        self.status.configure(text=("✓ Скачано: " if downloaded else "✓ Отправлено: ") + path, foreground=GREEN)
        if downloaded:
            self._list_local()
        else:
            self._remote_list(self.remote_path)

    def error(self, msg):
        if self.alive():
            self.status.configure(text="Ошибка: " + msg, foreground=ACCENT)

    def destroy(self):
        try:
            self.win.destroy()
        except tk.TclError:
            pass
