"""Shared Tk UI helpers: dark theme, chat window, misc."""
import time
import tkinter as tk
from tkinter import ttk

BG = "#1e1f24"
PANEL = "#2a2c33"
PANEL2 = "#34363f"
FG = "#e8e8ea"
MUTED = "#9a9ca5"
ACCENT = "#ef443b"
ACCENT_HOVER = "#ff5a50"
GREEN = "#3ecf6e"
FONT = ("Segoe UI", 10)
FONT_B = ("Segoe UI", 10, "bold")
FONT_BIG = ("Segoe UI", 22, "bold")
FONT_TITLE = ("Segoe UI", 12, "bold")


def apply_theme(root):
    root.configure(bg=BG)
    st = ttk.Style(root)
    st.theme_use("clam")
    st.configure(".", background=BG, foreground=FG, fieldbackground=PANEL2, font=FONT,
                 bordercolor=PANEL2, lightcolor=PANEL2, darkcolor=PANEL2, troughcolor=PANEL)
    st.configure("TFrame", background=BG)
    st.configure("Panel.TFrame", background=PANEL)
    st.configure("TLabel", background=BG, foreground=FG)
    st.configure("Panel.TLabel", background=PANEL, foreground=FG)
    st.configure("Muted.TLabel", background=PANEL, foreground=MUTED)
    st.configure("MutedBg.TLabel", background=BG, foreground=MUTED)
    st.configure("Big.TLabel", background=PANEL, foreground=FG, font=FONT_BIG)
    st.configure("Title.TLabel", background=PANEL, foreground=FG, font=FONT_TITLE)
    st.configure("TitleBg.TLabel", background=BG, foreground=FG, font=FONT_TITLE)
    st.configure("TButton", background=PANEL2, foreground=FG, padding=(10, 5), borderwidth=0)
    st.map("TButton", background=[("active", "#444754"), ("disabled", PANEL)],
           foreground=[("disabled", MUTED)])
    st.configure("Accent.TButton", background=ACCENT, foreground="white", font=FONT_B, padding=(14, 6))
    st.map("Accent.TButton", background=[("active", ACCENT_HOVER), ("disabled", PANEL2)])
    st.configure("Tool.TButton", background=PANEL, foreground=FG, padding=(8, 3))
    st.map("Tool.TButton", background=[("active", PANEL2)])
    st.configure("TCheckbutton", background=PANEL, foreground=FG)
    st.map("TCheckbutton", background=[("active", PANEL)])
    st.configure("Bg.TCheckbutton", background=BG, foreground=FG)
    st.map("Bg.TCheckbutton", background=[("active", BG)])
    st.configure("TEntry", fieldbackground=PANEL2, foreground=FG, insertcolor=FG, padding=5)
    st.configure("TCombobox", fieldbackground=PANEL2, foreground=FG, background=PANEL2,
                 arrowcolor=FG, padding=3)
    st.map("TCombobox", fieldbackground=[("readonly", PANEL2)], foreground=[("readonly", FG)])
    root.option_add("*TCombobox*Listbox.background", PANEL2)
    root.option_add("*TCombobox*Listbox.foreground", FG)
    st.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG, rowheight=24,
                 borderwidth=0)
    st.map("Treeview", background=[("selected", ACCENT)], foreground=[("selected", "white")])
    st.configure("Treeview.Heading", background=PANEL2, foreground=FG, relief="flat")
    st.map("Treeview.Heading", background=[("active", "#444754")])
    st.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor=PANEL2)
    st.configure("TNotebook", background=BG, borderwidth=0)
    st.configure("TNotebook.Tab", background=PANEL, foreground=FG, padding=(12, 5))
    st.map("TNotebook.Tab", background=[("selected", PANEL2)])
    st.configure("TMenubutton", background=PANEL, foreground=FG, padding=(8, 3))
    st.configure("Vertical.TScrollbar", background=PANEL2, arrowcolor=FG)
    st.configure("Horizontal.TScrollbar", background=PANEL2, arrowcolor=FG)


def center(win, w, h, parent=None):
    win.update_idletasks()
    if parent is not None and parent.winfo_viewable():
        x = parent.winfo_rootx() + (parent.winfo_width() - w) // 2
        y = parent.winfo_rooty() + (parent.winfo_height() - h) // 2
    else:
        x = (win.winfo_screenwidth() - w) // 2
        y = (win.winfo_screenheight() - h) // 2
    win.geometry(f"{w}x{h}+{max(0, x)}+{max(0, y)}")


def human_size(n):
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if n < 1024 or unit == "ТБ":
            return f"{n:.0f} {unit}" if unit == "Б" else f"{n:.1f} {unit}"
        n /= 1024


class ChatWindow:
    """Text chat between both sides of a session."""

    def __init__(self, root, title, send_fn, my_name):
        self.send_fn = send_fn
        self.my_name = my_name
        self.win = tk.Toplevel(root)
        self.win.title(title)
        self.win.configure(bg=BG)
        self.win.protocol("WM_DELETE_WINDOW", self.hide)
        center(self.win, 420, 460)
        self.text = tk.Text(self.win, bg=PANEL, fg=FG, insertbackground=FG, relief="flat",
                            font=FONT, wrap="word", state="disabled", padx=8, pady=8)
        self.text.tag_configure("me", foreground="#8ab4ff")
        self.text.tag_configure("peer", foreground=ACCENT_HOVER)
        self.text.tag_configure("sys", foreground=MUTED)
        self.text.pack(fill="both", expand=True, padx=8, pady=(8, 4))
        bottom = ttk.Frame(self.win)
        bottom.pack(fill="x", padx=8, pady=(0, 8))
        self.entry = ttk.Entry(bottom)
        self.entry.pack(side="left", fill="x", expand=True)
        self.entry.bind("<Return>", lambda e: self._send())
        ttk.Button(bottom, text="Отправить", style="Accent.TButton", command=self._send).pack(
            side="left", padx=(6, 0))

    def _append(self, who, text, tag):
        self.text.configure(state="normal")
        stamp = time.strftime("%H:%M")
        self.text.insert("end", f"[{stamp}] {who}: ", tag)
        self.text.insert("end", text + "\n")
        self.text.configure(state="disabled")
        self.text.see("end")

    def _send(self):
        msg = self.entry.get().strip()
        if not msg:
            return
        self.entry.delete(0, "end")
        if self.send_fn(msg):
            self._append(self.my_name, msg, "me")
        else:
            self.system("Не удалось отправить сообщение")

    def receive(self, who, text):
        self._append(who, text, "peer")
        self.show()
        self.win.bell()

    def system(self, text):
        self.text.configure(state="normal")
        self.text.insert("end", text + "\n", "sys")
        self.text.configure(state="disabled")
        self.text.see("end")

    def show(self):
        self.win.deiconify()
        self.win.lift()
        self.entry.focus_set()

    def hide(self):
        self.win.withdraw()

    def destroy(self):
        try:
            self.win.destroy()
        except tk.TclError:
            pass
