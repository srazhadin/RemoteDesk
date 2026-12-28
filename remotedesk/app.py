"""Main window of RemoteDesk."""
import os
import queue
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk
import webbrowser

try:
    import pystray
    from PIL import Image as PILImage
    HAS_TRAY = True
except ImportError:
    HAS_TRAY = False

from . import APP_NAME, APP_VERSION, GITHUB_REPO
from .config import Config, format_id
from .host import DEFAULT_PERMS, HostService
from .net import check_relay_accessible, discover_lan, local_ips, send_wol
from .overlay import PointerOverlay, PrivacyCurtain
from . import updater, upnp
from .ui_common import (ACCENT, BG, FG, GREEN, MUTED, PANEL, PANEL2, ChatWindow, apply_theme,
                        center, human_size)
from .viewer import ViewerSession

CONSENT_TIMEOUT = 60


class App:
    def __init__(self):
        self.cfg = Config()
        self.root = tk.Tk()
        self.root.title(f"{APP_NAME} {APP_VERSION}")
        self._set_icon()
        apply_theme(self.root)
        center(self.root, 900, 600)
        self.root.minsize(820, 540)
        self._q = queue.Queue()
        self.viewer_sessions = []
        self.consent_dialogs = {}
        self.session_panels = {}
        self._last_clip = None
        self._clip_ignore = None
        self.wan_ip = None
        self._protected_rects = []
        self._protected_focused = False
        self._update_info = None
        self._update_banner = None
        self._tray_icon = None
        self._tray_notified = False
        self._build()
        self.host = HostService(self)
        self.host.start()
        self.refresh_identity()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        if HAS_TRAY:
            self._start_tray()
        self.root.after(20, self._pump)
        self.root.after(200, self._update_protected_state)
        self.root.after(1000, self._clip_poll)
        self.root.after(300, self.scan_lan)
        self.root.after(2000, lambda: self.check_updates(silent=True))
        threading.Thread(target=self._resolve_internet_access, daemon=True).start()
        if "--updated" in sys.argv:
            self.statusbar.configure(
                text=f"✓ Программа успешно обновлена до версии {APP_VERSION}",
                foreground=GREEN,
            )

    # ------------------------------------------------------------------ thread -> UI dispatcher
    def _set_icon(self):
        base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        ico_path = os.path.join(base, "assets", "icon.ico")
        png_path = os.path.join(base, "assets", "icon.png")
        if sys.platform == "win32" and os.path.exists(ico_path):
            try:
                self.root.iconbitmap(default=ico_path)
                return
            except tk.TclError:
                pass
        if os.path.exists(png_path):
            try:
                self._icon_img = tk.PhotoImage(file=png_path)
                self.root.iconphoto(True, self._icon_img)
            except tk.TclError:
                pass

    def ui(self, fn, *args):
        self._q.put((fn, args))

    def _pump(self):
        try:
            while True:
                fn, args = self._q.get_nowait()
                try:
                    fn(*args)
                except Exception as e:  # never kill the UI loop
                    print("UI error:", e)
        except queue.Empty:
            pass
        self.root.after(20, self._pump)

    # ------------------------------------------------------------------ layout
    def _build(self):
        header = tk.Frame(self.root, bg=ACCENT, height=46)
        header.pack(fill="x")
        tk.Label(header, text=f"  ◆ {APP_NAME} v{APP_VERSION}", bg=ACCENT, fg="white",
                 font=("Segoe UI", 15, "bold")).pack(side="left", pady=6)
        hb = tk.Frame(header, bg=ACCENT)
        hb.pack(side="right", padx=8)
        for text, cmd in (("⟳ Обновления", lambda: self.check_updates(silent=False)),
                          ("⚙ Настройки", self.open_settings),
                          ("ⓘ О программе", self.about)):
            tk.Button(hb, text=text, command=cmd, bg=ACCENT, fg="white", relief="flat", bd=0,
                      activebackground="#ff5a50", activeforeground="white",
                      font=("Segoe UI", 10)).pack(side="left", padx=6)

        self.banner_slot = tk.Frame(self.root, bg=BG)
        self.banner_slot.pack(fill="x")

        body = ttk.Frame(self.root)
        body.pack(fill="both", expand=True, padx=14, pady=14)
        body.columnconfigure(0, weight=1, uniform="c")
        body.columnconfigure(1, weight=1, uniform="c")
        body.rowconfigure(1, weight=1)

        # ---- this workstation
        left = ttk.Frame(body, style="Panel.TFrame", padding=16)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 7))
        ttk.Label(left, text="Это рабочее место", style="Title.TLabel").pack(anchor="w")
        ttk.Label(left, text="Ваш адрес (ID):", style="Muted.TLabel").pack(anchor="w", pady=(12, 0))
        row = ttk.Frame(left, style="Panel.TFrame")
        row.pack(anchor="w", fill="x")
        self.id_label = ttk.Label(row, text="", style="Big.TLabel")
        self.id_label.pack(side="left")
        ttk.Button(row, text="Копировать", command=self.copy_id).pack(side="right")
        ttk.Label(left, text="Код сессии (сообщите его тому, кто подключается):",
                  style="Muted.TLabel").pack(anchor="w", pady=(10, 0))
        row2 = ttk.Frame(left, style="Panel.TFrame")
        row2.pack(anchor="w", fill="x")
        self.code_label = ttk.Label(row2, text="", style="Big.TLabel", foreground=ACCENT)
        self.code_label.pack(side="left")
        ttk.Button(row2, text="⟳ Новый код", command=self.new_code).pack(side="right")
        row_wan = ttk.Frame(left, style="Panel.TFrame")
        row_wan.pack(anchor="w", fill="x", pady=(10, 0))
        self.wan_label = ttk.Label(row_wan, text="Адрес для интернета: определение...", style="Panel.TLabel")
        self.wan_label.pack(side="left")
        self.copy_wan_btn = ttk.Button(row_wan, text="Копировать адрес", command=self.copy_wan_address)
        self.copy_wan_btn.pack(side="right")
        self.copy_wan_btn.state(["disabled"])

        self.upnp_label = ttk.Label(left, text="Роутер: проверка UPnP...", style="Muted.TLabel")
        self.upnp_label.pack(anchor="w")
        self.ip_label = ttk.Label(left, text="", style="Muted.TLabel", justify="left")
        self.ip_label.pack(anchor="w")
        self.listen_label = ttk.Label(left, text="Прямые подключения: запуск...", style="Muted.TLabel")
        self.listen_label.pack(anchor="w")
        self.relay_label = ttk.Label(left, text="Relay-сервер (Интернет): не настроен", style="Muted.TLabel")
        self.relay_label.pack(anchor="w")
        self.accept_var = tk.BooleanVar(value=bool(self.cfg["accept_incoming"]))
        ttk.Checkbutton(left, text="Разрешить входящие подключения", variable=self.accept_var,
                        command=self._toggle_accept).pack(anchor="w", pady=(10, 0))

        # ---- remote desk
        right = ttk.Frame(body, style="Panel.TFrame", padding=16)
        right.grid(row=0, column=1, sticky="nsew", padx=(7, 0))
        ttk.Label(right, text="Удалённое рабочее место", style="Title.TLabel").pack(anchor="w")
        ttk.Label(right, text="ID или IP-адрес удалённого компьютера:", style="Muted.TLabel").pack(
            anchor="w", pady=(12, 2))
        self.target_var = tk.StringVar()
        self.target_var.trace_add("write", lambda *_: self._update_trust_hint())
        te = ttk.Entry(right, textvariable=self.target_var, font=("Segoe UI", 14))
        te.pack(fill="x")
        te.bind("<Return>", lambda e: self.connect())
        ttk.Label(right, text="Код сессии удалённого компьютера:", style="Muted.TLabel").pack(
            anchor="w", pady=(10, 2))
        self.code_var = tk.StringVar()
        ce = ttk.Entry(right, textvariable=self.code_var, font=("Segoe UI", 14))
        ce.pack(fill="x")
        ce.bind("<Return>", lambda e: self.connect())
        ttk.Button(right, text="Подключиться  ➜", style="Accent.TButton", command=self.connect).pack(
            fill="x", pady=(14, 0))
        self.trust_hint_label = ttk.Label(
            right, text="После подключения удалённый пользователь должен подтвердить доступ.",
            style="Muted.TLabel", wraplength=380)
        self.trust_hint_label.pack(anchor="w", pady=(8, 0))

        # ---- bottom: favorites + recent + LAN + trusted
        nb = ttk.Notebook(body)
        nb.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(14, 0))
        fav = ttk.Frame(nb, style="Panel.TFrame")
        rec = ttk.Frame(nb, style="Panel.TFrame")
        lan = ttk.Frame(nb, style="Panel.TFrame")
        tr = ttk.Frame(nb, style="Panel.TFrame")
        nb.add(fav, text="⭐ Избранное")
        nb.add(rec, text="Недавние сеансы")
        nb.add(lan, text="Локальная сеть")
        nb.add(tr, text="Доверенные ПК")

        self.fav_tree = self._tree(fav, ("Адрес", "Имя", "MAC (WoL)", "Заметка"))
        self.fav_tree.bind("<Double-1>", lambda e: self._pick_and_connect(self.fav_tree))
        fb = ttk.Frame(fav, style="Panel.TFrame")
        fb.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Button(fb, text="+ Добавить", command=self._add_favorite_dialog).pack(side="left")
        ttk.Button(fb, text="⚡ Разбудить (WoL)", command=self._wake_selected_favorite).pack(side="left", padx=6)
        ttk.Button(fb, text="Удалить", command=self._remove_favorite).pack(side="right")

        self.recent_tree = self._tree(rec, ("Адрес", "Имя"))
        self.recent_tree.bind("<Double-1>", lambda e: self._pick(self.recent_tree))
        rb = ttk.Frame(rec, style="Panel.TFrame")
        rb.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Button(rb, text="⭐ В избранное", command=self._add_recent_to_favorites).pack(side="left")
        ttk.Button(rb, text="Удалить из списка", command=self._remove_recent).pack(side="right")
        self.lan_tree = self._tree(lan, ("ID", "Имя", "IP"))
        self.lan_tree.bind("<Double-1>", lambda e: self._pick(self.lan_tree))
        lb = ttk.Frame(lan, style="Panel.TFrame")
        lb.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Button(lb, text="⟳ Поиск", command=self.scan_lan).pack(side="right")
        self.trusted_tree = self._tree(tr, ("ID", "Имя", "Права"))
        tb = ttk.Frame(tr, style="Panel.TFrame")
        tb.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Button(tb, text="Запретить автоподключение", command=self._revoke_selected_trusted).pack(side="right")
        self.refresh_favorites()
        self.refresh_recent()
        self.refresh_trusted()

        self.statusbar = ttk.Label(self.root, text="Готово", style="MutedBg.TLabel", padding=(14, 0, 14, 6))
        self.statusbar.pack(fill="x")

    def _tree(self, parent, cols):
        tree = ttk.Treeview(parent, columns=cols, show="headings", height=6)
        for c in cols:
            tree.heading(c, text=c)
            tree.column(c, width=150)
        tree.pack(fill="both", expand=True, padx=6, pady=6)
        return tree

    def _pick(self, tree):
        sel = tree.selection()
        if sel:
            vals = tree.item(sel[0], "values")
            self.target_var.set(vals[0])

    def _pick_and_connect(self, tree):
        self._pick(tree)
        t = self.target_var.get().strip()
        if t and self.cfg.get_trust_token(t):
            self.connect()

    def refresh_favorites(self):
        if not hasattr(self, "fav_tree"):
            return
        self.fav_tree.delete(*self.fav_tree.get_children())
        for idx, f in enumerate(self.cfg["favorites"] or []):
            target = f.get("target", "")
            name = f.get("name", target)
            if self.cfg.get_trust_token(target):
                name = f"⚡ {name}"
            self.fav_tree.insert("", "end", iid=f"fav_{idx}",
                                 values=(target, name, f.get("mac", ""), f.get("note", "")))

    def _add_favorite_dialog(self, default_target="", default_name=""):
        target = simpledialog.askstring("Избранное", "ID или IP-адрес компьютера:",
                                        initialvalue=default_target, parent=self.root)
        if not target or not target.strip():
            return
        name = simpledialog.askstring("Избранное", "Название (имя компьютера):",
                                      initialvalue=default_name or target.strip(), parent=self.root) or target.strip()
        mac = simpledialog.askstring("Избранное", "MAC-адрес для Wake-on-LAN (необязательно):",
                                     initialvalue="", parent=self.root) or ""
        note = simpledialog.askstring("Избранное", "Заметка (необязательно):",
                                      initialvalue="", parent=self.root) or ""
        self.cfg.add_favorite(target.strip(), name.strip(), mac.strip(), note.strip())
        self.refresh_favorites()

    def _add_recent_to_favorites(self):
        sel = self.recent_tree.selection()
        if not sel:
            return
        vals = self.recent_tree.item(sel[0], "values")
        target = vals[0]
        name = str(vals[1]).lstrip("⚡ ").strip()
        self._add_favorite_dialog(target, name)

    def _remove_favorite(self):
        sel = self.fav_tree.selection()
        if not sel:
            return
        target = self.fav_tree.item(sel[0], "values")[0]
        self.cfg.remove_favorite(target)
        self.refresh_favorites()

    def _wake_selected_favorite(self):
        sel = self.fav_tree.selection()
        if not sel:
            messagebox.showinfo(APP_NAME, "Выберите компьютер из списка избранных", parent=self.root)
            return
        vals = self.fav_tree.item(sel[0], "values")
        mac = vals[2] if len(vals) > 2 else ""
        if not mac:
            messagebox.showwarning(APP_NAME, "Для этого ПК не указан MAC-адрес", parent=self.root)
            return
        try:
            send_wol(mac)
            self.statusbar.configure(text=f"⚡ Magic Packet (Wake-on-LAN) отправлен на {mac}")
        except Exception as e:
            messagebox.showerror("Wake-on-LAN", str(e), parent=self.root)

    def refresh_recent(self):
        self.recent_tree.delete(*self.recent_tree.get_children())
        for r in self.cfg["recent"]:
            target = r.get("target", "")
            name = r.get("name", "")
            if self.cfg.get_trust_token(target):
                name = f"⚡ {name}" if name else "⚡ Доверенный"
            self.recent_tree.insert("", "end", values=(target, name))

    def refresh_trusted(self):
        if not hasattr(self, "trusted_tree"):
            return
        self.trusted_tree.delete(*self.trusted_tree.get_children())
        perm_names = {"control": "управление", "clipboard": "буфер", "files": "файлы", "system": "блокировка"}
        for pid, entry in (self.cfg["trusted_peers"] or {}).items():
            if not isinstance(entry, dict):
                continue
            p = entry.get("perms") or {}
            p_str = ", ".join(lbl for k, lbl in perm_names.items() if p.get(k)) or "просмотр"
            self.trusted_tree.insert("", "end", iid=pid, values=(format_id(pid), entry.get("name", pid), p_str))

    def _revoke_selected_trusted(self):
        sel = self.trusted_tree.selection()
        if not sel:
            return
        for pid in sel:
            self.cfg.revoke_trusted_peer(pid)
            for s in list(self.host.sessions):
                if str(s.peer_id) == str(pid):
                    s.send_safe({"t": "revoke_trust", "id": self.cfg["id"]})
        self.refresh_trusted()

    def _update_trust_hint(self):
        if not hasattr(self, "trust_hint_label"):
            return
        target = self.target_var.get().strip()
        if target and self.cfg.get_trust_token(target):
            self.trust_hint_label.configure(
                text="⚡ Доверенный ПК — можно подключиться автоматически без кода!",
                foreground=GREEN,
            )
        else:
            self.trust_hint_label.configure(
                text="После подключения удалённый пользователь должен подтвердить доступ.",
                foreground=MUTED,
            )

    def _remove_recent(self):
        sel = self.recent_tree.selection()
        if not sel:
            return
        target = self.recent_tree.item(sel[0], "values")[0]
        self.cfg["recent"] = [r for r in self.cfg["recent"] if r.get("target") != target]
        self.cfg.save()
        self.refresh_recent()

    def scan_lan(self):
        def work():
            found = discover_lan(1.2)
            self.ui(self._show_lan, found)
        threading.Thread(target=work, daemon=True).start()

    def _show_lan(self, found):
        self.lan_tree.delete(*self.lan_tree.get_children())
        for f in found:
            if f["id"] == str(self.cfg["id"]):
                continue
            self.lan_tree.insert("", "end", values=(format_id(f["id"]), f["name"], f["ip"]))

    # ------------------------------------------------------------------ identity / status
    def refresh_identity(self):
        self.id_label.configure(text=format_id(self.cfg["id"]))
        self.code_label.configure(text=self.host.session_code)
        ips = local_ips()
        self.ip_label.configure(text="IP в локальной сети: " + (", ".join(ips) if ips else "нет"))

    def set_listen_status(self, text):
        self.listen_label.configure(text=f"Прямые подключения: {text}")

    def set_relay_status(self, text):
        if text == "онлайн":
            self.relay_label.configure(
                text="Relay-сервер (Интернет): 🟢 онлайн (ID доступен по всему миру)",
                foreground=GREEN
            )
        elif text == "не настроен":
            self.relay_label.configure(
                text="Relay-сервер (Интернет): ⚪ не настроен (нажмите ⚙ Настройки)",
                foreground=MUTED
            )
        elif "ошибка" in text.lower() or "оффлайн" in text.lower():
            self.relay_label.configure(
                text=f"Relay-сервер (Интернет): 🔴 {text}",
                foreground=ACCENT
            )
        else:
            self.relay_label.configure(text=f"Relay-сервер: {text}", foreground=MUTED)

    def copy_id(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(str(self.cfg["id"]))
        self._clip_ignore = str(self.cfg["id"])
        self.statusbar.configure(text="ID скопирован в буфер обмена")

    def copy_wan_address(self):
        if self.wan_ip:
            addr = f"{self.wan_ip}:{self.cfg['direct_port']}"
            self.root.clipboard_clear()
            self.root.clipboard_append(addr)
            self._clip_ignore = addr
            self.statusbar.configure(text=f"Внешний интернет-адрес скопирован: {addr}")

    def _resolve_internet_access(self):
        wan = upnp.get_wan_ip()
        port = int(self.cfg["direct_port"])
        upnp_ok, upnp_msg = upnp.forward_port_upnp(port)
        self.ui(self._update_internet_status, wan, port, upnp_ok, upnp_msg)

    def _update_internet_status(self, wan, port, upnp_ok, upnp_msg):
        self.wan_ip = wan
        if wan:
            self.wan_label.configure(text=f"Внешний адрес: {wan}:{port}")
            self.copy_wan_btn.state(["!disabled"])
        else:
            self.wan_label.configure(text="Внешний адрес: оффлайн")
        self.upnp_label.configure(text=f"Роутер: {upnp_msg}",
                                  foreground=GREEN if upnp_ok else MUTED)

    def new_code(self):
        self.host.refresh_code()
        self.refresh_identity()

    def _toggle_accept(self):
        self.cfg["accept_incoming"] = self.accept_var.get()
        self.cfg.save()
        self.host.restart_network()

    # ------------------------------------------------------------------ outgoing
    def connect(self):
        target = self.target_var.get().strip()
        code = self.code_var.get().strip()
        if not target:
            messagebox.showwarning(APP_NAME, "Введите ID или IP-адрес удалённого компьютера", parent=self.root)
            return
        token = self.cfg.get_trust_token(target)
        if not code and not token:
            messagebox.showwarning(APP_NAME, "Введите код сессии, который отображается на удалённом компьютере",
                                   parent=self.root)
            return
        ViewerSession(self, target, code, trust_token=token).start()

    # ------------------------------------------------------------------ incoming: consent
    def ask_consent(self, session, answer):
        ConsentDialog(self, session, answer)

    def cancel_consent(self, session):
        d = self.consent_dialogs.pop(session, None)
        if d:
            d.cancelled_by_peer()

    def on_host_session_started(self, session):
        self.session_panels[session] = SessionPanel(self, session)
        session.overlay = PointerOverlay(self.root, session.monitor_geom)
        self.statusbar.configure(text=f"К вам подключён: {session.peer_name}")

    def on_host_session_ended(self, session):
        if getattr(session, "privacy_curtain", None):
            session.privacy_curtain.destroy()
            session.privacy_curtain = None
        if getattr(session, "overlay", None):
            session.overlay.destroy()
            session.overlay = None
        panel = self.session_panels.pop(session, None)
        if panel:
            panel.destroy()
        self.statusbar.configure(text=f"Сеанс с {session.peer_name} завершён")
        self.host.refresh_code()
        self.refresh_identity()

    def show_overlay_pointer(self, session, sx, sy, label):
        if getattr(session, "overlay", None):
            session.overlay.show_pointer(sx, sy, label)

    def hide_overlay_pointer(self, session):
        if getattr(session, "overlay", None):
            session.overlay.hide_pointer()

    def add_overlay_ripple(self, session, sx, sy):
        if getattr(session, "overlay", None):
            session.overlay.add_ripple(sx, sy)

    def overlay_draw(self, session, x0, y0, x1, y1, color):
        if getattr(session, "overlay", None):
            session.overlay.draw_segment(x0, y0, x1, y1, color=color)

    def overlay_clear_draw(self, session):
        if getattr(session, "overlay", None):
            session.overlay.clear_drawings()

    def set_privacy_curtain(self, session, enabled):
        curtain = getattr(session, "privacy_curtain", None)
        if enabled:
            if curtain is None:
                session.privacy_curtain = PrivacyCurtain(self.root, session.monitor_geom)
        else:
            if curtain is not None:
                curtain.destroy()
                session.privacy_curtain = None

    def get_all_windows(self):
        wins = [self.root]
        for p in list(self.session_panels.values()):
            if getattr(p, "win", None):
                wins.append(p.win)
        for c in list(self.consent_dialogs.values()):
            if getattr(c, "win", None):
                wins.append(c.win)
        return wins

    def _update_protected_state(self):
        """Cache protected window bounds and focus state on the UI thread."""
        rects = []
        for w in self.get_all_windows():
            try:
                if w and w.winfo_exists() and w.winfo_viewable():
                    rects.append((w.winfo_rootx(), w.winfo_rooty(), w.winfo_width(), w.winfo_height()))
            except tk.TclError:
                pass
        self._protected_rects = rects
        try:
            self._protected_focused = (self.root.focus_displayof() is not None)
        except tk.TclError:
            self._protected_focused = False
        self.root.after(200, self._update_protected_state)

    def on_chat(self, session, text):
        panel = self.session_panels.get(session)
        if panel:
            panel.chat.receive(session.peer_name, text)

    def notify_file_received(self, session, path):
        panel = self.session_panels.get(session)
        if panel:
            panel.chat.system(f"Получен файл: {path}")

    # ------------------------------------------------------------------ clipboard sync
    def _read_clip(self):
        try:
            return self.root.clipboard_get()
        except tk.TclError:
            return None

    def set_clipboard_from_remote(self, text):
        if text and text != self._read_clip():
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self._last_clip = text

    def _clip_poll(self):
        try:
            text = self._read_clip()
            if text is not None and text != self._last_clip:
                first = self._last_clip is None
                self._last_clip = text
                if not first and len(text) < 1_000_000:
                    self.host.broadcast_clipboard(text)
                    for vs in list(self.viewer_sessions):
                        if vs.window and vs.window.clip_sync.get() and vs.perms.get("clipboard"):
                            vs.send({"t": "clip", "text": text})
        finally:
            self.root.after(800, self._clip_poll)

    # ------------------------------------------------------------------ updates
    def check_updates(self, silent=False):
        repo = updater.normalize_repo(self.cfg["github_repo"] or GITHUB_REPO)
        if not repo:
            if not silent:
                messagebox.showinfo(
                    APP_NAME,
                    "Репозиторий GitHub для обновлений ещё не указан.\n"
                    "Откройте «⚙ Настройки» и введите его в формате owner/repo.",
                    parent=self.root,
                )
            return
        if silent and not self.cfg["auto_check_updates"]:
            return

        def worker():
            try:
                info = updater.check_for_update(repo, APP_VERSION)
            except Exception as e:
                if not silent:
                    self.ui(lambda err=str(e): messagebox.showwarning(
                        APP_NAME, f"Не удалось проверить обновления:\n{err}", parent=self.root))
                return
            if info:
                self._update_info = info
                self.ui(self._on_update_found, info, silent)
            elif not silent:
                self.ui(lambda: messagebox.showinfo(
                    APP_NAME, f"У вас установлена последняя версия ({APP_VERSION}).", parent=self.root))

        threading.Thread(target=worker, daemon=True).start()

    def _on_update_found(self, info, silent):
        self._show_update_banner(info)
        if not silent:
            UpdateDialog(self, info)

    def _show_update_banner(self, info):
        self._hide_update_banner()
        bar = tk.Frame(self.banner_slot, bg="#183828", highlightthickness=1, highlightbackground=GREEN)
        bar.pack(fill="x", padx=14, pady=(10, 0))
        self._update_banner = bar
        tk.Label(
            bar,
            text=f"  🔔 Доступно обновление {APP_NAME} {info['version']} (текущая {APP_VERSION})",
            bg="#183828", fg="white", font=("Segoe UI", 10, "bold"),
        ).pack(side="left", pady=6)
        tk.Button(
            bar, text="✕", command=self._hide_update_banner,
            bg="#183828", fg="#a8c3b4", relief="flat", bd=0,
            activebackground="#214c37", activeforeground="white", font=("Segoe UI", 10),
        ).pack(side="right", padx=(4, 8), pady=4)
        tk.Button(
            bar, text="Обновить сейчас", command=lambda: UpdateDialog(self, info),
            bg=GREEN, fg="#0b1f15", relief="flat", bd=0, padx=10, pady=2,
            activebackground="#69f0ae", activeforeground="#0b1f15", font=("Segoe UI", 9, "bold"),
        ).pack(side="right", padx=6, pady=4)

    def _hide_update_banner(self):
        if self._update_banner is not None:
            try:
                self._update_banner.destroy()
            except tk.TclError:
                pass
            self._update_banner = None

    # ------------------------------------------------------------------ dialogs
    def open_settings(self):
        SettingsDialog(self)

    def about(self):
        messagebox.showinfo(
            APP_NAME,
            f"{APP_NAME} {APP_VERSION}\n\nУдалённый доступ уровня AnyDesk.\n"
            "• Видеопоток H.264 (Zero-Latency) + адаптивный битрейт до 144 FPS\n"
            "• Сквозное шифрование X25519 + AES-256-GCM\n"
            "• Подключение по 9-значному ID (LAN / Relay) или IP\n"
            "• Постоянный пароль, доверенные ПК, избранное, Wake-on-LAN\n"
            "• Передача файлов и папок, буфер обмена, чат, запись MP4, рисование, приватность",
            parent=self.root)

    def _start_tray(self):
        if not HAS_TRAY or self._tray_icon is not None:
            return
        base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        png_path = os.path.join(base, "assets", "icon.png")
        try:
            img = PILImage.open(png_path) if os.path.exists(png_path) else PILImage.new("RGB", (64, 64), ACCENT)
        except Exception:
            img = PILImage.new("RGB", (64, 64), ACCENT)
        menu = pystray.Menu(
            pystray.MenuItem("Открыть RemoteDesk", lambda _icon, _item: self.ui(self.show_window), default=True),
            pystray.MenuItem("Копировать мой ID", lambda _icon, _item: self.ui(self.copy_id)),
            pystray.MenuItem("Выход", lambda _icon, _item: self.ui(self.force_quit)),
        )
        self._tray_icon = pystray.Icon(APP_NAME, img, f"{APP_NAME} {APP_VERSION}", menu)
        threading.Thread(target=self._tray_icon.run, daemon=True).start()

    def show_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def on_close(self):
        if HAS_TRAY and self.cfg["minimize_to_tray"]:
            self.root.withdraw()
            if not self._tray_notified and self._tray_icon is not None:
                self._tray_notified = True
                try:
                    self._tray_icon.notify("RemoteDesk продолжает работать в фоне (трей)", APP_NAME)
                except Exception:
                    pass
            return
        self.force_quit()

    def force_quit(self):
        active = len(self.host.sessions) + len(self.viewer_sessions)
        if active and not messagebox.askyesno(APP_NAME, "Есть активные сеансы. Завершить их и выйти?",
                                              parent=self.root):
            return
        for vs in list(self.viewer_sessions):
            vs.disconnect()
        self.host.stop()
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
            self._tray_icon = None
        self.root.destroy()

    def run(self):
        self.root.mainloop()


# ====================================================================== consent dialog
class ConsentDialog:
    """Shown on the controlled PC: the local user must explicitly allow the session."""

    def __init__(self, app, session, answer):
        self.app = app
        self.session = session
        self.answer = answer
        self.done = False
        self.left = CONSENT_TIMEOUT
        app.consent_dialogs[session] = self
        w = self.win = tk.Toplevel(app.root)
        w.title("Входящее подключение")
        w.configure(bg=PANEL)
        w.resizable(False, False)
        w.attributes("-topmost", True)
        center(w, 470, 425)
        w.protocol("WM_DELETE_WINDOW", self.reject)
        ttk.Label(w, text="⚠ Запрос на удалённый доступ", style="Title.TLabel").pack(anchor="w", padx=18, pady=(16, 6))
        info = (f"Пользователь «{session.peer_name}» (ID {format_id(session.peer_id)})\n"
                f"хочет подключиться к вашему компьютеру.\n"
                f"Источник: {session.origin}\n"
                f"Код безопасности: {session.conn.fingerprint}")
        ttk.Label(w, text=info, style="Panel.TLabel", justify="left").pack(anchor="w", padx=18)
        ttk.Label(w, text="Разрешения:", style="Muted.TLabel").pack(anchor="w", padx=18, pady=(12, 2))
        self.vars = {}
        labels = {"control": "Управление мышью и клавиатурой", "clipboard": "Синхронизация буфера обмена",
                  "files": "Передача файлов", "system": "Блокировка компьютера"}
        for k, text in labels.items():
            v = tk.BooleanVar(value=DEFAULT_PERMS[k])
            self.vars[k] = v
            ttk.Checkbutton(w, text=text, variable=v).pack(anchor="w", padx=26)
        self.remember_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            w, text="⚡ Запомнить этот ПК (автоподключение без кода и подтверждения)",
            variable=self.remember_var,
        ).pack(anchor="w", padx=18, pady=(10, 0))
        ttk.Label(w, text="Разрешайте доступ только тем, кого вы знаете!", style="Muted.TLabel",
                  foreground=ACCENT).pack(anchor="w", padx=18, pady=(8, 0))
        btns = ttk.Frame(w, style="Panel.TFrame")
        btns.pack(fill="x", padx=18, pady=14, side="bottom")
        self.reject_btn = ttk.Button(btns, text=f"Отклонить ({self.left})", command=self.reject)
        self.reject_btn.pack(side="right")
        ttk.Button(btns, text="Принять", style="Accent.TButton", command=self.accept).pack(side="right", padx=8)
        w.bell()
        w.lift()
        w.focus_force()
        self._tick()

    def _tick(self):
        if self.done:
            return
        self.left -= 1
        if self.left <= 0:
            self.reject()
            return
        try:
            self.reject_btn.configure(text=f"Отклонить ({self.left})")
        except tk.TclError:
            return
        self.win.after(1000, self._tick)

    def _finish(self, perms, remember=False):
        if self.done:
            return
        self.done = True
        self.app.consent_dialogs.pop(self.session, None)
        try:
            self.win.destroy()
        except tk.TclError:
            pass
        self.answer(perms, remember)

    def accept(self):
        self._finish({k: v.get() for k, v in self.vars.items()}, bool(self.remember_var.get()))

    def reject(self):
        self._finish(None, False)

    def cancelled_by_peer(self):
        self.done = True
        try:
            self.win.destroy()
        except tk.TclError:
            pass


# ====================================================================== session panel (host side)
class SessionPanel:
    """Always-visible panel on the controlled PC while someone is connected."""

    def __init__(self, app, session):
        self.app = app
        self.session = session
        w = self.win = tk.Toplevel(app.root)
        w.title("Активный сеанс удалённого доступа")
        w.configure(bg=PANEL)
        w.resizable(False, False)
        w.attributes("-topmost", True)
        w.protocol("WM_DELETE_WINDOW", self.disconnect)
        w.update_idletasks()
        sw = w.winfo_screenwidth()
        w.geometry(f"340x335+{sw - 360}+40")
        tk.Frame(w, bg=ACCENT, height=4).pack(fill="x")
        ttk.Label(w, text="● К вам подключены", style="Title.TLabel", foreground=ACCENT).pack(
            anchor="w", padx=14, pady=(10, 0))
        ttk.Label(w, text=f"{session.peer_name}  (ID {format_id(session.peer_id)})",
                  style="Panel.TLabel").pack(anchor="w", padx=14)
        self.timer = ttk.Label(w, text="00:00:00", style="Muted.TLabel")
        self.timer.pack(anchor="w", padx=14, pady=(0, 6))
        self.vars = {}
        labels = {"control": "Управление мышью/клавиатурой", "clipboard": "Буфер обмена",
                  "files": "Передача файлов", "system": "Блокировка компьютера"}
        for k, text in labels.items():
            v = tk.BooleanVar(value=session.perms.get(k, False))
            self.vars[k] = v
            ttk.Checkbutton(w, text=text, variable=v, command=self._perms_changed).pack(anchor="w", padx=18)
        self.trust_var = tk.BooleanVar(value=app.cfg.is_trusted_peer(session.peer_id))
        ttk.Checkbutton(
            w, text="⚡ Автоподключение без кода",
            variable=self.trust_var, command=self._trust_changed,
        ).pack(anchor="w", padx=18, pady=(8, 0))
        btns = ttk.Frame(w, style="Panel.TFrame")
        btns.pack(fill="x", padx=14, pady=12, side="bottom")
        ttk.Button(btns, text="💬 Чат", command=lambda: self.chat.show()).pack(side="left")
        ttk.Button(btns, text="Отключить", style="Accent.TButton", command=self.disconnect).pack(side="right")
        self.chat = ChatWindow(app.root, f"Чат — {session.peer_name}",
                               lambda t: session.send_safe({"t": "chat", "text": t}), app.cfg["name"])
        self.chat.hide()
        self.chat.system(f"Сеанс начат. Код безопасности: {session.conn.fingerprint}")
        self._tick()

    def _tick(self):
        try:
            el = int(time.time() - self.session.started_at)
            self.timer.configure(text=f"Длительность: {el // 3600:02d}:{el % 3600 // 60:02d}:{el % 60:02d}")
            self.win.after(1000, self._tick)
        except tk.TclError:
            pass

    def _perms_changed(self):
        self.session.set_perms({k: v.get() for k, v in self.vars.items()})

    def _trust_changed(self):
        if self.trust_var.get():
            self.session.grant_trust()
        else:
            self.session.revoke_trust()

    def disconnect(self):
        self.session.close("Удалённый пользователь завершил сеанс")

    def destroy(self):
        self.chat.destroy()
        try:
            self.win.destroy()
        except tk.TclError:
            pass


# ====================================================================== settings
class SettingsDialog:
    def __init__(self, app):
        self.app = app
        cfg = app.cfg
        w = self.win = tk.Toplevel(app.root)
        w.title("Настройки сети и сервера Relay")
        w.configure(bg=PANEL)
        w.resizable(False, False)
        w.transient(app.root)
        w.grab_set()
        center(w, 550, 650, app.root)
        frm = ttk.Frame(w, style="Panel.TFrame", padding=18)
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(1, weight=1)

        self.vars = {
            "name": tk.StringVar(value=cfg["name"]),
            "relay_host": tk.StringVar(value=cfg["relay_host"]),
            "relay_port": tk.StringVar(value=str(cfg["relay_port"])),
            "direct_port": tk.StringVar(value=str(cfg["direct_port"])),
            "download_dir": tk.StringVar(value=cfg["download_dir"]),
            "github_repo": tk.StringVar(value=cfg["github_repo"]),
            "auto_check_updates": tk.BooleanVar(value=bool(cfg["auto_check_updates"])),
            "minimize_to_tray": tk.BooleanVar(value=bool(cfg["minimize_to_tray"])),
            "hw_accel": tk.BooleanVar(value=bool(cfg["hw_accel"])),
            "unattended_pw": tk.StringVar(value=""),
        }
        self._clear_unattended = False

        # Name
        r = 0
        ttk.Label(frm, text="Отображаемое имя:", style="Panel.TLabel").grid(row=r, column=0, sticky="w", pady=5)
        ttk.Entry(frm, textvariable=self.vars["name"]).grid(row=r, column=1, sticky="ew", pady=5, padx=(8, 0))

        # Relay host + Test button
        r += 1
        ttk.Label(frm, text="Relay-сервер (VPS / IP):", style="Panel.TLabel").grid(row=r, column=0, sticky="w", pady=5)
        rh_box = ttk.Frame(frm, style="Panel.TFrame")
        rh_box.grid(row=r, column=1, sticky="ew", pady=5, padx=(8, 0))
        rh_box.columnconfigure(0, weight=1)
        ttk.Entry(rh_box, textvariable=self.vars["relay_host"]).grid(row=0, column=0, sticky="ew")
        self.test_btn = ttk.Button(rh_box, text="⚡ Проверить", command=self.test_relay)
        self.test_btn.grid(row=0, column=1, padx=(6, 0))

        # Relay test feedback label
        r += 1
        self.test_status_lbl = ttk.Label(frm, text="Укажите адрес сервера (напр. relay.myvps.com или 185.x.x.x)",
                                         style="Muted.TLabel")
        self.test_status_lbl.grid(row=r, column=1, sticky="w", padx=(8, 0), pady=(0, 4))

        # Relay port
        r += 1
        ttk.Label(frm, text="Порт relay-сервера:", style="Panel.TLabel").grid(row=r, column=0, sticky="w", pady=5)
        ttk.Entry(frm, textvariable=self.vars["relay_port"]).grid(row=r, column=1, sticky="ew", pady=5, padx=(8, 0))

        # Direct port
        r += 1
        ttk.Label(frm, text="Порт прямых подключений:", style="Panel.TLabel").grid(row=r, column=0, sticky="w", pady=5)
        ttk.Entry(frm, textvariable=self.vars["direct_port"]).grid(row=r, column=1, sticky="ew", pady=5, padx=(8, 0))

        # Download directory
        r += 1
        ttk.Label(frm, text="Папка для загрузок:", style="Panel.TLabel").grid(row=r, column=0, sticky="w", pady=5)
        ttk.Entry(frm, textvariable=self.vars["download_dir"]).grid(row=r, column=1, sticky="ew", pady=5, padx=(8, 0))

        # GitHub repo for updates
        r += 1
        ttk.Label(frm, text="GitHub (обновления):", style="Panel.TLabel").grid(row=r, column=0, sticky="w", pady=5)
        gh_box = ttk.Frame(frm, style="Panel.TFrame")
        gh_box.grid(row=r, column=1, sticky="ew", pady=5, padx=(8, 0))
        gh_box.columnconfigure(0, weight=1)
        ttk.Entry(gh_box, textvariable=self.vars["github_repo"]).grid(row=0, column=0, sticky="ew")
        ttk.Button(gh_box, text="⟳ Проверить", command=self.check_github_now).grid(row=0, column=1, padx=(6, 0))

        r += 1
        ttk.Checkbutton(frm, text="Автоматически проверять обновления при запуске",
                        variable=self.vars["auto_check_updates"]).grid(
            row=r, column=1, sticky="w", padx=(8, 0), pady=(0, 4)
        )

        r += 1
        ttk.Checkbutton(frm, text="Сворачивать в системный трей при закрытии окна",
                        variable=self.vars["minimize_to_tray"]).grid(
            row=r, column=1, sticky="w", padx=(8, 0), pady=(0, 4)
        )

        r += 1
        ttk.Checkbutton(frm, text="Аппаратное ускорение GPU (NVENC / AMF / QSV + OpenGL)",
                        variable=self.vars["hw_accel"]).grid(
            row=r, column=1, sticky="w", padx=(8, 0), pady=(0, 6)
        )

        # Unattended password
        r += 1
        ttk.Label(frm, text="Постоянный пароль:", style="Panel.TLabel").grid(row=r, column=0, sticky="w", pady=5)
        pw_box = ttk.Frame(frm, style="Panel.TFrame")
        pw_box.grid(row=r, column=1, sticky="ew", pady=5, padx=(8, 0))
        pw_box.columnconfigure(0, weight=1)
        ttk.Entry(pw_box, textvariable=self.vars["unattended_pw"], show="*").grid(row=0, column=0, sticky="ew")
        ttk.Button(pw_box, text="Сбросить", command=self._reset_unattended_pw).grid(row=0, column=1, padx=(6, 0))

        r += 1
        pw_hint = "Установлен (оставьте пустым, чтобы не менять)" if cfg.has_unattended_password() else "Не задан (введите, чтобы входить без подтверждения)"
        self.pw_hint_lbl = ttk.Label(frm, text=pw_hint, style="Muted.TLabel")
        self.pw_hint_lbl.grid(row=r, column=1, sticky="w", padx=(8, 0), pady=(0, 4))

        # Instructions banner
        r += 1
        info_text = (
            "✦ Подключение по 9-значному ID через Интернет (Relay):\n"
            "Сервер ретрансляции позволяет подключаться через любые NAT, файрволы и 4G/5G.\n"
            "Трафик защищён сквозным шифрованием (X25519 + AES-256-GCM) — сервер ничего не видит.\n"
            "• Запуск на Linux VPS:  docker compose up -d\n"
            "• Запуск на Windows:    RemoteDeskRelay.exe --port 7071"
        )
        ttk.Label(frm, text=info_text, style="Muted.TLabel", justify="left").grid(
            row=r, column=0, columnspan=2, sticky="w", pady=(10, 0)
        )

        # Buttons
        r += 1
        btns = ttk.Frame(frm, style="Panel.TFrame")
        btns.grid(row=r, column=0, columnspan=2, sticky="e", pady=(16, 0))
        ttk.Button(btns, text="Отмена", command=w.destroy).pack(side="right")
        ttk.Button(btns, text="Сохранить", style="Accent.TButton", command=self.save).pack(side="right", padx=8)

    def _reset_unattended_pw(self):
        self._clear_unattended = True
        self.vars["unattended_pw"].set("")
        self.pw_hint_lbl.configure(text="Будет удалён после сохранения", foreground=ACCENT)

    def check_github_now(self):
        raw = self.vars["github_repo"].get().strip()
        repo = updater.normalize_repo(raw)
        if not repo:
            messagebox.showwarning("Обновления", "Укажите репозиторий в формате owner/repo\n(например: ivan/remotedesk)",
                                   parent=self.win)
            return
        self.vars["github_repo"].set(repo)
        self.app.cfg["github_repo"] = repo
        self.app.cfg.save()
        self.app.check_updates(silent=False)

    def _normalize_host_port(self):
        raw_host = self.vars["relay_host"].get().strip()
        if ":" in raw_host:
            h, p = raw_host.rsplit(":", 1)
            if p.isdigit():
                self.vars["relay_host"].set(h.strip())
                self.vars["relay_port"].set(p.strip())
                return h.strip(), int(p.strip())
        port_str = self.vars["relay_port"].get().strip()
        port = int(port_str) if port_str.isdigit() else 7071
        return raw_host, port

    def test_relay(self):
        try:
            host, port = self._normalize_host_port()
        except Exception:
            self.test_status_lbl.configure(text="⚠ Неверный адрес или порт", foreground=ACCENT)
            return
        if not host:
            self.test_status_lbl.configure(text="⚠ Введите адрес сервера", foreground=ACCENT)
            return

        self.test_btn.state(["disabled"])
        self.test_status_lbl.configure(text=f"Проверка {host}:{port}...", foreground=MUTED)

        def worker():
            ok, msg = check_relay_accessible(host, port)
            def update():
                try:
                    self.test_btn.state(["!disabled"])
                    if ok:
                        self.test_status_lbl.configure(text=f"✓ {msg}", foreground=GREEN)
                    else:
                        self.test_status_lbl.configure(text=f"✗ {msg}", foreground=ACCENT)
                except tk.TclError:
                    pass
            self.app.ui(update)

        threading.Thread(target=worker, daemon=True).start()

    def save(self):
        try:
            host, rp = self._normalize_host_port()
            dp = int(self.vars["direct_port"].get())
            assert 0 < rp < 65536 and 0 < dp < 65536
        except (ValueError, AssertionError):
            messagebox.showerror("Настройки", "Неверный номер порта", parent=self.win)
            return
        raw_gh = self.vars["github_repo"].get().strip()
        gh = updater.normalize_repo(raw_gh) if raw_gh else ""
        if raw_gh and not gh:
            messagebox.showerror("Настройки", "Неверный формат GitHub-репозитория.\nУкажите: owner/repo", parent=self.win)
            return
        cfg = self.app.cfg
        cfg["name"] = self.vars["name"].get().strip() or cfg["name"]
        cfg["relay_host"] = host
        cfg["relay_port"] = rp
        cfg["direct_port"] = dp
        cfg["download_dir"] = self.vars["download_dir"].get().strip() or cfg["download_dir"]
        cfg["github_repo"] = gh
        cfg["auto_check_updates"] = bool(self.vars["auto_check_updates"].get())
        cfg["minimize_to_tray"] = bool(self.vars["minimize_to_tray"].get())
        cfg["hw_accel"] = bool(self.vars["hw_accel"].get())
        new_pw = self.vars["unattended_pw"].get().strip()
        if self._clear_unattended:
            cfg.set_unattended_password("")
        elif new_pw:
            cfg.set_unattended_password(new_pw)
        cfg.save()
        self.app.host.restart_network()
        self.win.destroy()


# ====================================================================== update dialog
class UpdateDialog:
    def __init__(self, app, info):
        self.app = app
        self.info = info
        self.cancel_ev = threading.Event()
        self.downloading = False
        w = self.win = tk.Toplevel(app.root)
        w.title("Обновление RemoteDesk")
        w.configure(bg=PANEL)
        w.resizable(False, False)
        w.transient(app.root)
        w.grab_set()
        center(w, 500, 380, app.root)
        w.protocol("WM_DELETE_WINDOW", self._on_cancel)

        frm = ttk.Frame(w, style="Panel.TFrame", padding=18)
        frm.pack(fill="both", expand=True)

        ttk.Label(frm, text=f"Доступна новая версия: {APP_NAME} {info['version']}",
                  style="Title.TLabel", foreground=GREEN).pack(anchor="w")
        size_txt = f" ({human_size(info['asset_size'])})" if info.get("asset_size") else ""
        ttk.Label(frm, text=f"Установлена: {APP_VERSION}  →  Новая: {info['version']}{size_txt}",
                  style="Muted.TLabel").pack(anchor="w", pady=(2, 10))

        notes_box = tk.Text(frm, height=9, bg=PANEL2, fg=FG, relief="flat", bd=6,
                            font=("Segoe UI", 9), wrap="word")
        notes_box.insert("1.0", info.get("notes") or "")
        notes_box.configure(state="disabled")
        notes_box.pack(fill="both", expand=True)

        self.status_lbl = ttk.Label(frm, text="Нажмите кнопку ниже для установки обновления.", style="Muted.TLabel")
        self.status_lbl.pack(anchor="w", pady=(10, 4))

        self.pb = ttk.Progressbar(frm, mode="determinate", maximum=100)
        self.pb.pack(fill="x")

        btns = ttk.Frame(frm, style="Panel.TFrame")
        btns.pack(fill="x", pady=(14, 0))
        self.cancel_btn = ttk.Button(btns, text="Позже", command=self._on_cancel)
        self.cancel_btn.pack(side="right")

        self.can_auto = updater.can_self_update() and bool(info.get("download_url"))
        btn_text = "Установить обновление" if self.can_auto else "Открыть страницу релиза"
        self.install_btn = ttk.Button(btns, text=btn_text, style="Accent.TButton", command=self._start)
        self.install_btn.pack(side="right", padx=8)

    def _on_cancel(self):
        self.cancel_ev.set()
        try:
            self.win.destroy()
        except tk.TclError:
            pass

    def _start(self):
        if not self.can_auto:
            webbrowser.open(self.info["html_url"])
            self._on_cancel()
            return
        active = len(self.app.host.sessions) + len(self.app.viewer_sessions)
        if active and not messagebox.askyesno(
            APP_NAME,
            "Есть активные сеансы удалённого доступа.\nОни будут завершены для установки обновления. Продолжить?",
            parent=self.win,
        ):
            return
        self.downloading = True
        self.install_btn.state(["disabled"])
        self.cancel_btn.configure(text="Отмена")
        self.status_lbl.configure(text="Подключение к GitHub...")

        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        dest = os.path.join(exe_dir, "RemoteDesk.new.exe")
        if not os.access(exe_dir, os.W_OK):
            dest = os.path.join(tempfile.gettempdir(), "RemoteDesk.new.exe")

        def on_progress(done, total):
            pct = (done * 100 / total) if total else 0
            txt = f"Загрузка: {human_size(done)}" + (f" / {human_size(total)} ({pct:.0f}%)" if total else "")
            def ui_upd():
                try:
                    self.pb["value"] = pct
                    self.status_lbl.configure(text=txt)
                except tk.TclError:
                    pass
            self.app.ui(ui_upd)

        def worker():
            try:
                updater.download_update(self.info["download_url"], dest, on_progress, self.cancel_ev)
                self.app.ui(self._finish_install, dest)
            except Exception as e:
                def on_err(msg=str(e)):
                    try:
                        self.downloading = False
                        self.install_btn.state(["!disabled"])
                        self.cancel_btn.configure(text="Позже")
                        self.status_lbl.configure(text=f"Ошибка: {msg}", foreground=ACCENT)
                    except tk.TclError:
                        pass
                self.app.ui(on_err)

        threading.Thread(target=worker, daemon=True).start()

    def _finish_install(self, dest):
        try:
            self.status_lbl.configure(text="Перезапуск и установка обновления...", foreground=GREEN)
            self.win.update_idletasks()
        except tk.TclError:
            pass
        for vs in list(self.app.viewer_sessions):
            vs.disconnect()
        self.app.host.stop()
        updater.apply_windows_update(dest)
        os._exit(0)
