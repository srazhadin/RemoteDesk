"""Host side: accepts incoming sessions ONLY after the local user confirms them."""
import hmac
import json
import os
import secrets
import select
import socket
import string
import sys
import tempfile
import threading
import time
import zipfile

import mss

from . import APP_VERSION, winapi
from .capture import HAS_AV, HAS_DXCAM, H264Encoder, ScreenEncoder
from .net import (DISCOVERY_PORT, ConnectionClosed, SecureConn, recv_msg, send_msg,
                  tune_socket)

FILE_CHUNK = 64 * 1024
DEFAULT_PERMS = {"control": True, "clipboard": True, "files": True, "system": True}


def new_session_code():
    return "".join(secrets.choice(string.digits) for _ in range(6))


class HostService:
    def __init__(self, app):
        self.app = app
        self.cfg = app.cfg
        self.session_code = new_session_code()
        self.sessions = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._relay_wake = threading.Event()
        self._failed = 0
        self._blocked_until = 0.0
        self._listen_sock = None
        self._relay_sock = None
        self.relay_state = "не настроен"

    # ------------------------------------------------------------------ lifecycle
    def start(self):
        threading.Thread(target=self._discovery_loop, daemon=True).start()
        threading.Thread(target=self._listen_loop, daemon=True).start()
        threading.Thread(target=self._relay_loop, daemon=True).start()

    def stop(self):
        self._stop.set()
        for s in list(self.sessions):
            s.close("Программа на удалённом ПК закрыта")
        for sock in (self._listen_sock, self._relay_sock):
            try:
                if sock:
                    sock.close()
            except OSError:
                pass

    def restart_network(self):
        """Called after settings changed."""
        self._relay_wake.set()
        for sock in (self._listen_sock, self._relay_sock):
            try:
                if sock:
                    sock.close()
            except OSError:
                pass

    def refresh_code(self):
        self.session_code = new_session_code()
        return self.session_code

    # ------------------------------------------------------------------ LAN discovery responder
    def _discovery_loop(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("", DISCOVERY_PORT))
        except OSError:
            return
        while not self._stop.is_set():
            try:
                data, addr = s.recvfrom(4096)
                msg = json.loads(data.decode())
            except (OSError, ValueError):
                continue
            if msg.get("t") != "discover" or not self.cfg["accept_incoming"]:
                continue
            if msg.get("id") and str(msg["id"]) != str(self.cfg["id"]):
                continue
            reply = {"t": "here", "id": self.cfg["id"], "name": self.cfg["name"],
                     "port": self.cfg["direct_port"]}
            try:
                s.sendto(json.dumps(reply).encode(), addr)
            except OSError:
                pass

    # ------------------------------------------------------------------ direct TCP listener
    def _listen_loop(self):
        while not self._stop.is_set():
            if not self.cfg["accept_incoming"]:
                time.sleep(1)
                continue
            port = int(self.cfg["direct_port"])
            try:
                ls = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                ls.bind(("0.0.0.0", port))
                ls.listen(8)
                self._listen_sock = ls
            except OSError as e:
                self.app.ui(self.app.set_listen_status, f"порт {port} занят ({e.strerror})")
                time.sleep(5)
                continue
            self.app.ui(self.app.set_listen_status, f"слушает порт {port}")
            while not self._stop.is_set():
                try:
                    conn, addr = ls.accept()
                except OSError:
                    break
                if not self.cfg["accept_incoming"]:
                    conn.close()
                    continue
                self._spawn(conn, f"{addr[0]}")
            try:
                ls.close()
            except OSError:
                pass

    # ------------------------------------------------------------------ relay registration
    def _relay_loop(self):
        while not self._stop.is_set():
            self._relay_wake.clear()
            host = (self.cfg["relay_host"] or "").strip()
            if not host:
                self._set_relay("не настроен")
                self._relay_wake.wait(2)
                continue
            port = int(self.cfg["relay_port"])
            try:
                sock = socket.create_connection((host, port), timeout=10)
                tune_socket(sock)
                self._relay_sock = sock
                send_msg(sock, {"t": "register", "id": self.cfg["id"], "secret": self.cfg["secret"]})
                msg = recv_msg(sock)
                if msg.get("t") == "id_taken":
                    self.cfg.regenerate_id()
                    self.app.ui(self.app.refresh_identity)
                    sock.close()
                    continue
                if msg.get("t") != "registered":
                    raise ConnectionError(msg.get("msg", "ошибка регистрации"))
                self._set_relay("онлайн")
                sock.settimeout(90)
                while not self._stop.is_set():
                    msg = recv_msg(sock)
                    t = msg.get("t")
                    if t == "ping":
                        continue
                    elif t == "incoming":
                        threading.Thread(target=self._relay_accept,
                                         args=(host, port, msg.get("token")), daemon=True).start()
            except Exception as e:
                self._set_relay(f"оффлайн ({type(e).__name__})")
            finally:
                try:
                    if self._relay_sock:
                        self._relay_sock.close()
                except OSError:
                    pass
                self._relay_sock = None
            if not self._stop.is_set():
                self._relay_wake.wait(5)

    def _relay_accept(self, host, port, token):
        if not self.cfg["accept_incoming"]:
            return
        try:
            sock = socket.create_connection((host, port), timeout=10)
            send_msg(sock, {"t": "accept", "token": token})
            sock.settimeout(20)
            msg = recv_msg(sock)
            if msg.get("t") != "paired":
                sock.close()
                return
            sock.settimeout(None)
            self._spawn(sock, f"через relay {host}")
        except Exception:
            pass

    def _set_relay(self, state):
        if state != self.relay_state:
            self.relay_state = state
            self.app.ui(self.app.set_relay_status, state)

    # ------------------------------------------------------------------ sessions
    def _spawn(self, sock, origin):
        sess = HostSession(self, sock, origin)
        sess.start()

    def check_code(self, code):
        now = time.time()
        if now < self._blocked_until:
            return False, "Слишком много неверных попыток. Попробуйте позже."
        if hmac.compare_digest(str(code or ""), self.session_code):
            self._failed = 0
            return True, ""
        self._failed += 1
        if self._failed >= 5:
            self._failed = 0
            self._blocked_until = now + 60
            self.session_code = new_session_code()
            self.app.ui(self.app.refresh_identity)
        time.sleep(1.5)
        return False, "Неверный код сессии"

    def register(self, sess):
        with self._lock:
            self.sessions.append(sess)

    def unregister(self, sess):
        with self._lock:
            if sess in self.sessions:
                self.sessions.remove(sess)

    def broadcast_clipboard(self, text):
        for s in list(self.sessions):
            if s.active and s.perms.get("clipboard"):
                s.send_safe({"t": "clip", "text": text})


class HostSession(threading.Thread):
    def __init__(self, service, sock, origin):
        super().__init__(daemon=True)
        self.service = service
        self.app = service.app
        self.conn = SecureConn(sock, "host")
        self.origin = origin
        self.peer_name = "?"
        self.peer_id = "?"
        self.perms = dict(DEFAULT_PERMS)
        self.active = False
        self.started_at = 0.0
        self._stop = threading.Event()
        self._cond = threading.Condition()
        self._inflight = 0
        self._pending_quality = None
        self._pending_monitor = None
        self._force_full = False
        self._uploads = {}
        self._pressed = set()
        self._buttons = set()
        self.monitor_geom = None
        self.end_reason = ""
        self.host_active = False
        self.host_active_until = 0.0
        pos = winapi.cursor_pos()
        self.last_synthetic_time = 0.0
        self.last_synthetic_pos = pos
        self.last_host_pos = pos
        self._last_hover_protected = False
        self.codec = "jpeg"
        self.rtt_ms = 10.0
        self.privacy_curtain = None
        self.overlay = None

    # ------------------------------------------------------------------ helpers
    def send_safe(self, obj):
        try:
            self.conn.send_json(obj)
            return True
        except Exception:
            return False

    def close(self, reason=""):
        if self._stop.is_set():
            return
        self.end_reason = reason or self.end_reason
        if reason:
            self.send_safe({"t": "bye", "reason": reason})
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        self.conn.close()

    def set_perms(self, perms):
        self.perms.update(perms)
        if not self.perms.get("control"):
            self._release_all()
        self.send_safe({"t": "perms", "perms": self.perms})

    def grant_trust(self):
        token = self.service.cfg.grant_trusted_peer(self.peer_id, self.peer_name, self.perms)
        if token:
            self.send_safe({"t": "grant_trust", "token": token, "id": self.service.cfg["id"]})
            self.app.ui(self.app.refresh_trusted)

    def revoke_trust(self):
        self.service.cfg.revoke_trusted_peer(self.peer_id)
        self.send_safe({"t": "revoke_trust", "id": self.service.cfg["id"]})
        self.app.ui(self.app.refresh_trusted)

    # ------------------------------------------------------------------ main
    def run(self):
        try:
            self.conn.handshake()
            self.conn.sock.settimeout(30)
            kind, payload = self.conn.recv()
            hello = json.loads(payload.decode()) if kind == b"J" else {}
            if hello.get("t") != "hello":
                return
            self.peer_name = str(hello.get("name", "?"))[:64]
            self.peer_id = str(hello.get("id", "?"))[:16]
            peer_codecs = hello.get("codecs") or ["jpeg"]
            self.codec = "h264" if (HAS_AV and "h264" in peer_codecs) else "jpeg"

            trusted = self.service.cfg.verify_trusted_peer(self.peer_id, hello.get("trust_token"))
            granted_token = None
            if trusted is not None:
                perms = dict(trusted.get("perms") or DEFAULT_PERMS)
                if trusted.get("name") != self.peer_name:
                    trusted["name"] = self.peer_name
                    self.service.cfg.save()
            elif self.service.cfg.verify_unattended_password(hello.get("code")):
                perms = dict(DEFAULT_PERMS)
            else:
                if not str(hello.get("code") or "").strip():
                    self.send_safe({"t": "reject", "reason": "Автоподключение не разрешено на этом ПК. Введите 6-значный код сессии."})
                    return
                ok, err = self.service.check_code(hello.get("code"))
                if not ok:
                    self.send_safe({"t": "reject", "reason": err})
                    return
                self.send_safe({"t": "waiting"})
                # ---- ask the local user for confirmation ----
                done = threading.Event()
                result = {}

                def answer(p, remember=False):
                    result["perms"] = p
                    result["remember"] = bool(remember)
                    done.set()

                self.app.ui(self.app.ask_consent, self, answer)
                self.conn.sock.settimeout(10)
                while not done.wait(0.3):
                    if self._stop.is_set():
                        self.app.ui(self.app.cancel_consent, self)
                        return
                    # detect the viewer cancelling while we wait
                    readable, _, _ = select.select([self.conn.sock], [], [], 0.2)
                    if readable:
                        kind, payload = self.conn.recv()
                        msg = json.loads(payload.decode()) if kind == b"J" else {}
                        if msg.get("t") == "bye":
                            self.app.ui(self.app.cancel_consent, self)
                            return
                perms = result.get("perms")
                if not perms:
                    self.send_safe({"t": "reject", "reason": "Удалённый пользователь отклонил подключение"})
                    return
                if result.get("remember"):
                    granted_token = self.service.cfg.grant_trusted_peer(self.peer_id, self.peer_name, perms)
                    self.app.ui(self.app.refresh_trusted)

            self.perms = perms
            self.conn.sock.settimeout(None)
            with mss.mss() as s:
                monitors = [{"index": i, "width": m["width"], "height": m["height"],
                             "left": m["left"], "top": m["top"]}
                            for i, m in enumerate(s.monitors[1:], start=1)]
            self.monitor_geom = monitors[0] if monitors else None
            accept_msg = {"t": "accept", "perms": self.perms, "monitors": monitors,
                          "name": self.service.cfg["name"], "id": self.service.cfg["id"],
                          "version": APP_VERSION, "native_cursor": bool(HAS_DXCAM),
                          "codec": self.codec}
            if granted_token:
                accept_msg["trust_token"] = granted_token
            self.send_safe(accept_msg)
            self.active = True
            self.started_at = time.time()
            self.service.register(self)
            self.app.ui(self.app.on_host_session_started, self)
            threading.Thread(target=self._capture_loop, daemon=True).start()
            threading.Thread(target=self._host_activity_watcher, daemon=True).start()
            self._recv_loop()
        except (ConnectionClosed, OSError):
            pass
        except Exception as e:
            import traceback
            traceback.print_exc()
            self.end_reason = f"Ошибка: {e}"
        finally:
            was_active = self.active
            self.active = False
            self._release_all()
            self._stop.set()
            with self._cond:
                self._cond.notify_all()
            self.conn.close()
            for f in self._uploads.values():
                try:
                    f["file"].close()
                except Exception:
                    pass
            self.service.unregister(self)
            if was_active:
                self.app.ui(self.app.on_host_session_ended, self)

    # ------------------------------------------------------------------ screen streaming
    def _capture_loop(self):
        hw_accel = bool(self.service.cfg["hw_accel"])
        enc = H264Encoder(hw_accel=hw_accel) if self.codec == "h264" else ScreenEncoder()
        pkt_kind = b"H" if self.codec == "h264" else b"F"
        seq = 0
        last_enc_name = None
        try:
            while not self._stop.is_set():
                if self._pending_quality:
                    enc.set_quality(self._pending_quality)
                    self._pending_quality = None
                if self._pending_monitor:
                    enc.set_monitor(self._pending_monitor)
                    self._pending_monitor = None
                    m = enc.current_monitor()
                    self.monitor_geom = {"left": m["left"], "top": m["top"],
                                         "width": m["width"], "height": m["height"]}
                if self._force_full:
                    enc.force_full = True
                    self._force_full = False
                if hasattr(enc, "adapt_network"):
                    enc.adapt_network(self.rtt_ms, self._inflight)
                with self._cond:
                    while self._inflight >= 5 and not self._stop.is_set():
                        if not self._cond.wait(1.0):
                            self._inflight = max(0, self._inflight - 1)
                if self._stop.is_set():
                    break
                t0 = time.perf_counter()
                try:
                    frame = enc.grab(seq)
                except Exception:
                    # desktop switch (UAC / lock screen) - recreate capturer
                    time.sleep(0.5)
                    enc.close()
                    enc = H264Encoder(hw_accel=hw_accel) if self.codec == "h264" else ScreenEncoder()
                    last_enc_name = None
                    continue
                if frame is None:
                    self._stop.wait(0.002 if enc.using_dxcam else min(0.012, 1.0 / enc.fps))
                    continue
                enc_name = getattr(enc, "encoder_name", "")
                if enc_name and enc_name != last_enc_name:
                    last_enc_name = enc_name
                    self.send_safe({"t": "codec_info", "encoder": enc_name})
                with self._cond:
                    self._inflight += 1
                self.conn.send(pkt_kind, frame)
                seq = (seq + 1) & 0xFFFFFFFF
                if not enc.using_dxcam:
                    spent = time.perf_counter() - t0
                    delay = 1.0 / enc.fps - spent
                    if delay > 0:
                        self._stop.wait(delay)
        except Exception:
            self.close()
        finally:
            enc.close()

    # ------------------------------------------------------------------ incoming messages
    def _recv_loop(self):
        while not self._stop.is_set():
            kind, payload = self.conn.recv()
            if kind == b"J":
                self._handle(json.loads(payload.decode("utf-8")))
            elif kind == b"D":
                self._handle_upload_chunk(payload)

    def _to_screen(self, nx, ny):
        g = self.monitor_geom
        if not g:
            return None
        nx = min(max(float(nx), 0.0), 1.0)
        ny = min(max(float(ny), 0.0), 1.0)
        return (g["left"] + int(nx * (g["width"] - 1)), g["top"] + int(ny * (g["height"] - 1)))

    def _host_activity_watcher(self):
        while not self._stop.is_set():
            time.sleep(0.05)
            now = time.time()
            cur = winapi.cursor_pos()
            step_dx = abs(cur[0] - self.last_host_pos[0])
            step_dy = abs(cur[1] - self.last_host_pos[1])
            self.last_host_pos = cur
            if step_dx > 10 or step_dy > 10:
                syn_dx = abs(cur[0] - self.last_synthetic_pos[0])
                syn_dy = abs(cur[1] - self.last_synthetic_pos[1])
                if (now - self.last_synthetic_time > 0.15) or (syn_dx > 35 or syn_dy > 35):
                    self.host_active_until = now + 1.2
                    if not self.host_active:
                        self.host_active = True
                        self.send_safe({"t": "control_state", "host_active": True})
            if self.host_active and now > self.host_active_until:
                self.host_active = False
                self.last_synthetic_pos = cur
                self.last_host_pos = cur
                self.app.ui(self.app.hide_overlay_pointer, self)
                self.send_safe({"t": "control_state", "host_active": False})

    def _is_over_protected_ui(self, px, py):
        for (wx, wy, ww, wh) in getattr(self.app, "_protected_rects", ()):
            if wx <= px <= wx + ww and wy <= py <= wy + wh:
                # RemoteDesk window hit! Only allow titlebar buttons (close/minimize):
                is_title_btn = (py <= wy + 32) and (px >= wx + ww - 90)
                return True, is_title_btn
        return False, False

    def _release_all(self):
        for vk in list(self._pressed):
            winapi.key(vk, False)
        self._pressed.clear()
        for b in list(self._buttons):
            winapi.mouse_button(b, False)
        self._buttons.clear()

    def _handle(self, m):
        t = m.get("t")
        control = self.perms.get("control")
        if t == "ack":
            with self._cond:
                self._inflight = max(0, self._inflight - 1)
                self._cond.notify_all()
        elif t == "ping":
            self.send_safe({"t": "pong", "ts": m.get("ts")})
        elif t == "rtt_report":
            self.rtt_ms = float(m.get("rtt", 10.0))
        elif t == "privacy" and self.perms.get("system"):
            self.app.ui(self.app.set_privacy_curtain, self, bool(m.get("enabled")))
        elif t == "draw" and control:
            p0 = self._to_screen(m.get("x0", 0), m.get("y0", 0))
            p1 = self._to_screen(m.get("x1", 0), m.get("y1", 0))
            if p0 and p1:
                self.app.ui(self.app.overlay_draw, self, p0[0], p0[1], p1[0], p1[1],
                            str(m.get("color", "#ff3b30")))
        elif t == "draw_clear" and control:
            self.app.ui(self.app.overlay_clear_draw, self)
        elif t == "mouse_move" and control:
            p = self._to_screen(m["x"], m["y"])
            if p:
                is_prot, _ = self._is_over_protected_ui(*p)
                if is_prot != self._last_hover_protected:
                    self._last_hover_protected = is_prot
                    self.send_safe({"t": "hover_protected", "state": is_prot})

                if self.host_active and time.time() < self.host_active_until:
                    # Host physically moves mouse: show laser pointer on host screen
                    self.app.ui(self.app.show_overlay_pointer, self, p[0], p[1], self.peer_name)
                else:
                    # Normal mouse control: ALWAYS move mouse freely across the entire screen!
                    winapi.mouse_move(*p)
                    self.last_synthetic_time = time.time()
                    self.last_synthetic_pos = p
                    self.last_host_pos = p
        elif t == "mouse_btn" and control:
            p = self._to_screen(m["x"], m["y"])
            down = bool(m.get("down"))
            if p:
                # 1. Check if clicking on protected RemoteDesk settings area:
                is_prot, is_title_btn = self._is_over_protected_ui(*p)
                if is_prot and not is_title_btn:
                    # CLICKS ON SETTINGS ARE BLOCKED! Viewer keeps mouse control, but clicks don't change settings
                    if down:
                        self.send_safe({"t": "protected_notice", "msg": "Настройки RemoteDesk защищены от удалённых кликов"})
                    return

                # 2. If host physically has mouse priority right now:
                if self.host_active and time.time() < self.host_active_until:
                    if down:
                        # Pointer mode: click triggers expanding green ripple wave!
                        self.app.ui(self.app.add_overlay_ripple, self, p[0], p[1])
                    return

                # 3. Normal click execution
                winapi.mouse_move(*p)
                self.last_synthetic_time = time.time()
                self.last_synthetic_pos = p
                self.last_host_pos = p

            b = m.get("b")
            winapi.mouse_button(b, down)
            (self._buttons.add if down else self._buttons.discard)(b)
        elif t == "wheel" and control:
            if not (self.host_active and time.time() < self.host_active_until):
                winapi.mouse_wheel(int(m.get("d", 0)), bool(m.get("h")))
        elif t == "key" and control:
            if not (self.host_active and time.time() < self.host_active_until):
                if not getattr(self.app, "_protected_focused", False):
                    vk = int(m.get("vk", 0))
                    down = bool(m.get("down"))
                    winapi.key(vk, down, scan=m.get("scan"), extended=m.get("ext"))
                    (self._pressed.add if down else self._pressed.discard)(vk)
        elif t == "release_all":
            self._release_all()
        elif t == "combo" and control:
            self._combo(m.get("name"))
        elif t == "settings":
            if m.get("quality"):
                self._pending_quality = m["quality"]
            if m.get("monitor"):
                self._pending_monitor = int(m["monitor"])
        elif t == "refresh":
            self._force_full = True
        elif t == "clip" and self.perms.get("clipboard"):
            self.app.ui(self.app.set_clipboard_from_remote, str(m.get("text", "")))
        elif t == "chat":
            self.app.ui(self.app.on_chat, self, str(m.get("text", ""))[:4000])
        elif t == "bye":
            self.end_reason = "Удалённый пользователь завершил сеанс"
            self.close()
        elif t in ("ls", "get", "put_begin", "put_end", "mkdir", "delete"):
            if not self.perms.get("files"):
                self.send_safe({"t": "fs_error", "msg": "Передача файлов запрещена удалённой стороной"})
                return
            getattr(self, "_fs_" + t)(m)

    def _combo(self, name):
        V = winapi.VK
        if name == "lock":
            if self.perms.get("system"):
                winapi.lock_workstation()
            return
        combos = {
            "ctrl_shift_esc": (V["CTRL"], V["SHIFT"], V["ESC"]),
            "alt_tab": (V["ALT"], V["TAB"]),
            "win": (V["WIN"],),
            "win_r": (V["WIN"], V["R"]),
            "win_d": (V["WIN"], V["D"]),
            "win_e": (V["WIN"], V["E"]),
            "alt_f4": (V["ALT"], V["F4"]),
            "prtsc": (V["PRTSC"],),
        }
        if name in combos:
            winapi.key_combo(*combos[name])

    # ------------------------------------------------------------------ file manager
    def _fs_ls(self, m):
        path = m.get("path") or ""
        try:
            entries = []
            if not path:
                if sys.platform == "win32":
                    drives = os.listdrives() if hasattr(os, "listdrives") else \
                        [f"{c}:\\" for c in string.ascii_uppercase if os.path.exists(f"{c}:\\")]
                    for d in drives:
                        entries.append({"name": d, "dir": True, "size": 0, "mtime": 0})
                else:
                    entries.append({"name": "/", "dir": True, "size": 0, "mtime": 0})
                    if os.path.exists("/Volumes"):
                        entries.append({"name": "/Volumes", "dir": True, "size": 0, "mtime": 0})
                    home = os.path.expanduser("~")
                    entries.append({"name": home, "dir": True, "size": 0, "mtime": 0})
            else:
                with os.scandir(path) as it:
                    for e in it:
                        try:
                            st = e.stat()
                            entries.append({"name": e.name, "dir": e.is_dir(),
                                            "size": 0 if e.is_dir() else st.st_size,
                                            "mtime": st.st_mtime})
                        except OSError:
                            continue
            self.send_safe({"t": "ls_result", "path": path, "entries": entries,
                            "home": os.path.expanduser("~")})
        except OSError as e:
            self.send_safe({"t": "fs_error", "msg": f"{path}: {e.strerror}"})

    def _fs_mkdir(self, m):
        try:
            os.makedirs(m["path"], exist_ok=True)
            self.send_safe({"t": "fs_ok", "op": "mkdir"})
        except OSError as e:
            self.send_safe({"t": "fs_error", "msg": str(e)})

    def _fs_delete(self, m):
        try:
            p = m["path"]
            if os.path.isdir(p):
                os.rmdir(p)
            else:
                os.remove(p)
            self.send_safe({"t": "fs_ok", "op": "delete"})
        except OSError as e:
            self.send_safe({"t": "fs_error", "msg": str(e)})

    def _fs_get(self, m):
        threading.Thread(target=self._send_file, args=(m["path"], m["tid"]), daemon=True).start()

    def _send_file(self, path, tid):
        tmp_zip = None
        try:
            src_path = path
            send_name = os.path.basename(path.rstrip("\\/")) or "file"
            if os.path.isdir(path):
                fd, tmp_zip = tempfile.mkstemp(suffix=".zip")
                os.close(fd)
                send_name = send_name + ".zip"
                with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as zf:
                    for root, _dirs, files in os.walk(path):
                        for fn in files:
                            full = os.path.join(root, fn)
                            rel = os.path.relpath(full, os.path.dirname(path.rstrip("\\/")) or path)
                            try:
                                zf.write(full, rel)
                            except OSError:
                                pass
                src_path = tmp_zip
            size = os.path.getsize(src_path)
            self.send_safe({"t": "file_begin", "tid": tid, "size": size, "name": send_name})
            tid_b = tid.encode().ljust(16, b"\0")[:16]
            with open(src_path, "rb") as f:
                while not self._stop.is_set():
                    chunk = f.read(FILE_CHUNK)
                    if not chunk:
                        break
                    self.conn.send(b"D", tid_b + chunk)
            self.send_safe({"t": "file_end", "tid": tid})
        except Exception as e:
            self.send_safe({"t": "file_error", "tid": tid, "msg": str(e)})
        finally:
            if tmp_zip and os.path.exists(tmp_zip):
                try:
                    os.remove(tmp_zip)
                except OSError:
                    pass

    def _fs_put_begin(self, m):
        tid = m["tid"]
        name = os.path.basename(m.get("name", "file"))
        dest_dir = m.get("dir") or os.path.join(os.path.expanduser("~"), "Downloads")
        try:
            os.makedirs(dest_dir, exist_ok=True)
            path = os.path.join(dest_dir, name)
            base, ext = os.path.splitext(path)
            n = 1
            while os.path.exists(path):
                path = f"{base} ({n}){ext}"
                n += 1
            self._uploads[tid] = {"file": open(path, "wb"), "path": path}
            self.send_safe({"t": "put_ready", "tid": tid, "path": path})
        except OSError as e:
            self.send_safe({"t": "file_error", "tid": tid, "msg": str(e)})

    def _handle_upload_chunk(self, payload):
        if not self.perms.get("files"):
            return
        tid = payload[:16].rstrip(b"\0").decode()
        up = self._uploads.get(tid)
        if up:
            up["file"].write(payload[16:])

    def _fs_put_end(self, m):
        up = self._uploads.pop(m["tid"], None)
        if up:
            up["file"].close()
            self.send_safe({"t": "put_done", "tid": m["tid"], "path": up["path"]})
            self.app.ui(self.app.notify_file_received, self, up["path"])
