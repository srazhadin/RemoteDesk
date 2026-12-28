"""Transparent click-through overlay on the host for remote laser pointer & ripple animations."""
import math
import sys
import time
import tkinter as tk

from . import winapi

TRANSPARENT_KEY = "#010203"
GREEN_COLOR = "#00e676"
GREEN_GLOW = "#69f0ae"


class PointerOverlay:
    """Displays a non-intrusive green laser pointer and animated expanding click ripples

    on the host screen. Automatically cleans up every ripple when finished so nothing
    is left on the screen.
    """

    def __init__(self, root, monitor_geom=None):
        self.root = root
        self.win = tk.Toplevel(root)
        self.win.title("RemoteDeskPointerOverlay")
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.geom = monitor_geom or {"left": 0, "top": 0, "width": 1920, "height": 1080}
        gx, gy, gw, gh = self.geom["left"], self.geom["top"], self.geom["width"], self.geom["height"]
        self.win.geometry(f"{gw}x{gh}+{gx}+{gy}")

        if winapi.IS_WIN:
            self.win.attributes("-transparentcolor", TRANSPARENT_KEY)

        self.canvas = tk.Canvas(self.win, bg=TRANSPARENT_KEY, highlightthickness=0, cursor="arrow")
        self.canvas.pack(fill="both", expand=True)
        self._pointer_active = False
        self._rip_counter = 0
        self._setup_clickthrough()

    def _setup_clickthrough(self):
        if not winapi.IS_WIN:
            return
        self.win.update_idletasks()
        try:
            hwnd = winapi.user32.GetParent(self.win.winfo_id()) or self.win.winfo_id()
            GWL_EXSTYLE = -20
            WS_EX_LAYERED = 0x00080000
            WS_EX_TRANSPARENT = 0x00000020
            style = winapi.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            winapi.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED | WS_EX_TRANSPARENT)
        except Exception:
            pass

    def update_geom(self, geom):
        if not geom:
            return
        self.geom = geom
        gx, gy, gw, gh = geom["left"], geom["top"], geom["width"], geom["height"]
        self.win.geometry(f"{gw}x{gh}+{gx}+{gy}")

    def show_pointer(self, sx, sy, label="Удалённый помощник"):
        """Draw or move the second green pointer cursor at screen coordinate (sx, sy)."""
        ox = sx - self.geom["left"]
        oy = sy - self.geom["top"]

        self.canvas.delete("ptr")
        self._pointer_active = True

        pts = [
            ox, oy,
            ox, oy + 22,
            ox + 5, oy + 17,
            ox + 10, oy + 26,
            ox + 13, oy + 24,
            ox + 9, oy + 16,
            ox + 16, oy + 16
        ]
        self.canvas.create_polygon([p + 1 for p in pts], fill="#003311", outline="#003311", width=2, tags="ptr")
        self.canvas.create_polygon(pts, fill=GREEN_COLOR, outline="white", width=1.5, tags="ptr")

        lbl_x = ox + 20
        lbl_y = oy + 20
        tag_text = f"📍 {label}"
        box = self.canvas.create_text(lbl_x, lbl_y, text=tag_text, anchor="nw",
                                      fill="white", font=("Segoe UI", 9, "bold"), tags="ptr")
        bb = self.canvas.bbox(box)
        if bb:
            pad = 4
            pill = self.canvas.create_rectangle(bb[0] - pad, bb[1] - pad, bb[2] + pad, bb[3] + pad,
                                                fill="#1e1f24", outline=GREEN_COLOR, width=1.5, tags="ptr")
            self.canvas.tag_lower(pill, box)

    def hide_pointer(self):
        if self._pointer_active:
            self._pointer_active = False
            self.canvas.delete("ptr")

    def add_ripple(self, sx, sy):
        """Spawns an expanding green ripple wave around (sx, sy) that disappears at the end."""
        self._rip_counter += 1
        rip_id = f"rip_{self._rip_counter}"
        ox = sx - self.geom["left"]
        oy = sy - self.geom["top"]
        self._animate_ripple(rip_id, ox, oy, r=8)

    def draw_segment(self, sx0, sy0, sx1, sy1, color="#ff3b30", width=4):
        """Draw a whiteboard stroke segment on the host overlay."""
        ox0 = sx0 - self.geom["left"]
        oy0 = sy0 - self.geom["top"]
        ox1 = sx1 - self.geom["left"]
        oy1 = sy1 - self.geom["top"]
        self.canvas.create_line(ox0, oy0, ox1, oy1, fill=color, width=width,
                                capstyle="round", joinstyle="round", tags="draw")

    def clear_drawings(self):
        self.canvas.delete("draw")

    def _animate_ripple(self, rip_id, ox, oy, r):
        # Remove previous frame for this specific ripple
        self.canvas.delete(rip_id)

        if r <= 70:
            # Outer ring
            color = GREEN_COLOR if r < 40 else GREEN_GLOW
            width = 3 if r < 30 else (2 if r < 50 else 1)
            self.canvas.create_oval(ox - r, oy - r, ox + r, oy + r,
                                    outline=color, width=width, tags=rip_id)

            # Inner secondary ring
            if r > 18:
                ir = r - 12
                self.canvas.create_oval(ox - ir, oy - ir, ox + ir, oy + ir,
                                        outline=GREEN_GLOW, width=1, tags=rip_id)

            # Central pulse dot
            if r < 26:
                self.canvas.create_oval(ox - 3, oy - 3, ox + 3, oy + 3,
                                        fill=GREEN_COLOR, outline="white", width=1, tags=rip_id)

            # Next animation frame
            self.win.after(16, lambda: self._animate_ripple(rip_id, ox, oy, r + 4))
        else:
            # Finished: clean up completely so nothing is left on the screen
            self.canvas.delete(rip_id)

    def destroy(self):
        try:
            self.win.destroy()
        except tk.TclError:
            pass


class PrivacyCurtain:
    """Fullscreen black click-through curtain on host excluded from screen capture (WDA_EXCLUDEFROMCAPTURE)."""

    def __init__(self, root, monitor_geom=None):
        self.root = root
        self.win = tk.Toplevel(root)
        self.win.title("RemoteDeskPrivacyCurtain")
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg="black")
        geom = monitor_geom or {"left": 0, "top": 0, "width": 1920, "height": 1080}
        gx, gy, gw, gh = geom["left"], geom["top"], geom["width"], geom["height"]
        self.win.geometry(f"{gw}x{gh}+{gx}+{gy}")
        tk.Label(
            self.win,
            text="🔒 Режим приватности RemoteDesk\nЭкран скрыт для окружающих во время удалённого сеанса",
            bg="black", fg="#3a3d45", font=("Segoe UI", 14, "bold"), justify="center",
        ).place(relx=0.5, rely=0.5, anchor="center")
        self._apply_win_flags()

    def _apply_win_flags(self):
        if not winapi.IS_WIN:
            return
        self.win.update_idletasks()
        try:
            hwnd = winapi.user32.GetParent(self.win.winfo_id()) or self.win.winfo_id()
            GWL_EXSTYLE = -20
            WS_EX_LAYERED = 0x00080000
            WS_EX_TRANSPARENT = 0x00000020
            WS_EX_TOOLWINDOW = 0x00000080
            style = winapi.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            winapi.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW)
            # Exclude curtain from DXGI/GDI screen capture (WDA_EXCLUDEFROMCAPTURE = 0x11)
            winapi.user32.SetWindowDisplayAffinity(hwnd, 0x00000011)
        except Exception:
            pass

    def destroy(self):
        try:
            self.win.destroy()
        except tk.TclError:
            pass
