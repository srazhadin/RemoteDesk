"""Cross-platform hardware input injection and system API (Windows & macOS)."""
import ctypes
import ctypes.util
import os
import queue
import subprocess
import sys
import threading

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"

# ====================================================================== WINDOWS API
if IS_WIN:
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    ULONG_PTR = ctypes.c_size_t

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]

    user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
    user32.SendInput.restype = wintypes.UINT
    user32.MapVirtualKeyW.argtypes = (wintypes.UINT, wintypes.UINT)
    user32.MapVirtualKeyW.restype = wintypes.UINT
    user32.GetSystemMetrics.argtypes = (ctypes.c_int,)
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.GetCursorPos.argtypes = (ctypes.POINTER(wintypes.POINT),)

    INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
    MOUSEEVENTF_MOVE = 0x0001
    MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
    MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
    MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x0020, 0x0040
    MOUSEEVENTF_WHEEL, MOUSEEVENTF_HWHEEL = 0x0800, 0x1000
    MOUSEEVENTF_VIRTUALDESK, MOUSEEVENTF_ABSOLUTE = 0x4000, 0x8000
    KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP = 0x0001, 0x0002

    EXTENDED_VK = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2C, 0x2D, 0x2E,
                   0x5B, 0x5C, 0x5D, 0x6F, 0x90, 0xA3, 0xA5}

    _BUTTONS = {
        "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
        "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
    }

# ====================================================================== MACOS API (CoreGraphics / ApplicationServices)
cg = None
if IS_MAC:
    class CGPoint(ctypes.Structure):
        _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

    try:
        app_srv = ctypes.util.find_library("ApplicationServices") or \
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        cg = ctypes.cdll.LoadLibrary(app_srv)
        cg.CGEventCreateMouseEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, CGPoint, ctypes.c_uint32]
        cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
        cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        cg.CGEventPost.restype = None
        cg.CFRelease.argtypes = [ctypes.c_void_p]
        cg.CFRelease.restype = None
        cg.CGEventCreateScrollWheelEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int32]
        cg.CGEventCreateScrollWheelEvent.restype = ctypes.c_void_p
        cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
        cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
        cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
        cg.CGEventSetFlags.restype = None
        cg.CGEventCreate.argtypes = [ctypes.c_void_p]
        cg.CGEventCreate.restype = ctypes.c_void_p
        cg.CGEventGetLocation.argtypes = [ctypes.c_void_p]
        cg.CGEventGetLocation.restype = CGPoint
    except Exception:
        cg = None

# VK keycode definitions (viewer protocol uses these Windows VKs)
VK = {"CTRL": 0x11, "SHIFT": 0x10, "ALT": 0x12, "WIN": 0x5B, "ESC": 0x1B, "TAB": 0x09,
      "R": 0x52, "D": 0x44, "E": 0x45, "L": 0x4C, "DEL": 0x2E, "PRTSC": 0x2C, "F4": 0x73}

VK_TO_MAC_KEYCODE = {
    # Modifiers
    0x10: 0x38, 0xA0: 0x38, 0xA1: 0x3C,  # Shift
    0x11: 0x3B, 0xA2: 0x3B, 0xA3: 0x3E,  # Ctrl
    0x12: 0x3A, 0xA4: 0x3A, 0xA5: 0x3D,  # Alt/Option
    0x5B: 0x37, 0x5C: 0x36,              # Win / Cmd
    0x1B: 0x35, 0x09: 0x30, 0x20: 0x31,  # Esc, Tab, Space
    0x08: 0x33, 0x0D: 0x24, 0x2E: 0x75,  # Backspace, Enter, Delete
    # Arrows & Navigation
    0x25: 0x7B, 0x26: 0x7E, 0x27: 0x7C, 0x28: 0x7D,
    0x24: 0x73, 0x23: 0x77, 0x21: 0x74, 0x22: 0x79,  # Home, End, PageUp, PageDown
    # Punctuation
    0xBD: 0x1B, 0xBB: 0x18, 0xDB: 0x21, 0xDD: 0x1E, 0xDC: 0x2A,  # - = [ ] \
    0xBA: 0x29, 0xDE: 0x27, 0xBC: 0x2B, 0xBE: 0x2F, 0xBF: 0x2C, 0xC0: 0x32,  # ; ' , . / `
    # Letters (A-Z)
    0x41: 0x00, 0x42: 0x0B, 0x43: 0x08, 0x44: 0x02, 0x45: 0x0E, 0x46: 0x03, 0x47: 0x05,
    0x48: 0x04, 0x49: 0x22, 0x4A: 0x26, 0x4B: 0x28, 0x4C: 0x25, 0x4D: 0x2E, 0x4E: 0x2D,
    0x4F: 0x1F, 0x50: 0x23, 0x51: 0x0C, 0x52: 0x0F, 0x53: 0x01, 0x54: 0x11, 0x55: 0x20,
    0x56: 0x09, 0x57: 0x0D, 0x58: 0x07, 0x59: 0x10, 0x5A: 0x06,
    # Numbers (0-9)
    0x30: 0x1D, 0x31: 0x12, 0x32: 0x13, 0x33: 0x14, 0x34: 0x15, 0x35: 0x17,
    0x36: 0x16, 0x37: 0x1A, 0x38: 0x1C, 0x39: 0x19,
    # F1-F12
    0x70: 0x7A, 0x71: 0x78, 0x72: 0x63, 0x73: 0x76, 0x74: 0x60, 0x75: 0x61,
    0x76: 0x62, 0x77: 0x64, 0x78: 0x65, 0x79: 0x6D, 0x7A: 0x67, 0x7B: 0x6F,
}


def enable_high_res_timer():
    """Set Windows system timer resolution to 1ms for smooth 144 FPS pacing."""
    if not IS_WIN:
        return
    try:
        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:
        pass


def set_dpi_aware():
    if not IS_WIN:
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _win_send(*inputs):
    if not IS_WIN or not inputs:
        return
    arr = (INPUT * len(inputs))(*inputs)
    user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))


def _win_virtual_screen():
    return (user32.GetSystemMetrics(76), user32.GetSystemMetrics(77),
            max(1, user32.GetSystemMetrics(78)), max(1, user32.GetSystemMetrics(79)))


def _win_abs_coords(x, y):
    vx, vy, vw, vh = _win_virtual_screen()
    ax = int(round((x - vx) * 65535 / max(1, vw - 1)))
    ay = int(round((y - vy) * 65535 / max(1, vh - 1)))
    return max(0, min(65535, ax)), max(0, min(65535, ay))


_mac_buttons = set()


def mouse_move(x, y):
    if IS_WIN:
        ax, ay = _win_abs_coords(x, y)
        inp = INPUT(type=INPUT_MOUSE)
        inp.mi = MOUSEINPUT(ax, ay, 0, MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, 0, 0)
        _win_send(inp)
    elif IS_MAC and cg:
        pt = CGPoint(float(x), float(y))
        if "left" in _mac_buttons:
            ev_type, btn_code = 6, 0  # kCGEventLeftMouseDragged
        elif "right" in _mac_buttons:
            ev_type, btn_code = 7, 1  # kCGEventRightMouseDragged
        else:
            ev_type, btn_code = 5, 0  # kCGEventMouseMoved
        ev = cg.CGEventCreateMouseEvent(None, ev_type, pt, btn_code)
        if ev:
            cg.CGEventPost(0, ev)
            cg.CFRelease(ev)


def mouse_button(button, down):
    if IS_WIN:
        flags = _BUTTONS.get(button)
        if not flags:
            return
        inp = INPUT(type=INPUT_MOUSE)
        inp.mi = MOUSEINPUT(0, 0, 0, flags[0] if down else flags[1], 0, 0)
        _win_send(inp)
    elif IS_MAC and cg:
        if down:
            _mac_buttons.add(button)
        else:
            _mac_buttons.discard(button)
        cur_x, cur_y = cursor_pos()
        pt = CGPoint(float(cur_x), float(cur_y))
        if button == "left":
            ev_type, btn_code = (1 if down else 2), 0
        elif button == "right":
            ev_type, btn_code = (3 if down else 4), 1
        else:
            ev_type, btn_code = (25 if down else 26), 2
        ev = cg.CGEventCreateMouseEvent(None, ev_type, pt, btn_code)
        if ev:
            cg.CGEventPost(0, ev)
            cg.CFRelease(ev)


def mouse_wheel(delta, horizontal=False):
    if IS_WIN:
        inp = INPUT(type=INPUT_MOUSE)
        inp.mi = MOUSEINPUT(0, 0, ctypes.c_uint32(int(delta)).value,
                            MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL, 0, 0)
        _win_send(inp)
    elif IS_MAC and cg:
        lines = int(delta / 40) or (1 if delta > 0 else -1)
        # 1 = kCGScrollEventUnitLine
        ev = cg.CGEventCreateScrollWheelEvent(None, 1, 1, lines)
        if ev:
            cg.CGEventPost(0, ev)
            cg.CFRelease(ev)


def _win_key_input(vk, down, scan=None, extended=None):
    flags = 0 if down else KEYEVENTF_KEYUP
    if extended is None:
        extended = vk in EXTENDED_VK
    if extended:
        flags |= KEYEVENTF_EXTENDEDKEY
    if not scan:
        scan = user32.MapVirtualKeyW(vk, 0) & 0xFF
    inp = INPUT(type=INPUT_KEYBOARD)
    inp.ki = KEYBDINPUT(vk, int(scan), flags, 0, 0)
    return inp


_mac_mod_flags = 0
_MAC_VK_FLAG = {
    0x10: 0x20000, 0xA0: 0x20000, 0xA1: 0x20000,   # Shift
    0x11: 0x40000, 0xA2: 0x40000, 0xA3: 0x40000,   # Ctrl
    0x12: 0x80000, 0xA4: 0x80000, 0xA5: 0x80000,   # Alt / Option
    0x5B: 0x100000, 0x5C: 0x100000,                # Win / Command
}


def key(vk, down, scan=None, extended=None):
    global _mac_mod_flags
    if IS_WIN:
        if 0 < vk < 256:
            _win_send(_win_key_input(vk, down, scan=scan, extended=extended))
    elif IS_MAC and cg:
        flag_bit = _MAC_VK_FLAG.get(vk)
        if flag_bit:
            if down:
                _mac_mod_flags |= flag_bit
            else:
                _mac_mod_flags &= ~flag_bit
        mac_code = VK_TO_MAC_KEYCODE.get(vk)
        if mac_code is not None:
            ev = cg.CGEventCreateKeyboardEvent(None, mac_code, bool(down))
            if ev:
                if _mac_mod_flags:
                    cg.CGEventSetFlags(ev, _mac_mod_flags)
                cg.CGEventPost(0, ev)
                cg.CFRelease(ev)


def key_combo(*vks):
    if IS_WIN:
        seq = [_win_key_input(v, True) for v in vks] + [_win_key_input(v, False) for v in reversed(vks)]
        _win_send(*seq)
    elif IS_MAC and cg:
        for v in vks:
            key(v, True)
        for v in reversed(vks):
            key(v, False)


def lock_workstation():
    if IS_WIN:
        user32.LockWorkStation()
    elif IS_MAC:
        try:
            subprocess.run(["pmset", "displaysleepnow"], check=False)
        except OSError:
            pass


def cursor_pos():
    if IS_WIN:
        pt = wintypes.POINT()
        if user32.GetCursorPos(ctypes.byref(pt)):
            return pt.x, pt.y
        return 0, 0
    elif IS_MAC and cg:
        try:
            ev = cg.CGEventCreate(None)
            if ev:
                loc = cg.CGEventGetLocation(ev)
                cg.CFRelease(ev)
                return int(loc.x), int(loc.y)
        except Exception:
            pass
    return 0, 0


# ====================================================================== GLOBAL KEY HOOK (WINDOWS)
class GlobalKeyHook:
    """Low-level keyboard hook (WH_KEYBOARD_LL) to forward Win, Alt+Tab, Ctrl+Shift+Esc, etc."""

    def __init__(self, get_hwnd_fn, is_active_fn, on_key_fn):
        self.get_hwnd = get_hwnd_fn
        self.is_active = is_active_fn
        self.on_key = on_key_fn
        self.running = False
        self._hook = None
        self._tid = None
        self._q = queue.Queue()
        self._proc_ref = None

    def start(self):
        if not IS_WIN or self.running:
            return
        self.running = True
        threading.Thread(target=self._sender_loop, daemon=True).start()
        threading.Thread(target=self._hook_loop, daemon=True).start()

    def stop(self):
        if not self.running:
            return
        self.running = False
        self._q.put(None)
        if IS_WIN and self._tid:
            try:
                user32.PostThreadMessageW(self._tid, 0x0012, 0, 0)  # WM_QUIT
            except Exception:
                pass

    def _sender_loop(self):
        while True:
            item = self._q.get()
            if item is None:
                break
            try:
                self.on_key(*item)
            except Exception:
                pass

    def _hook_loop(self):
        WH_KEYBOARD_LL = 13
        WM_KEYDOWN, WM_SYSKEYDOWN = 0x0100, 0x0104
        WM_KEYUP, WM_SYSKEYUP = 0x0101, 0x0105
        LLKHF_EXTENDED = 0x01
        LLKHF_INJECTED = 0x10

        LRESULT = ctypes.c_ssize_t
        HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

        class KBDLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [
                ("vkCode", wintypes.DWORD),
                ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ULONG_PTR),
            ]

        user32.SetWindowsHookExW.argtypes = (ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD)
        user32.SetWindowsHookExW.restype = ctypes.c_void_p
        user32.CallNextHookEx.argtypes = (ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        user32.CallNextHookEx.restype = LRESULT
        user32.UnhookWindowsHookEx.argtypes = (ctypes.c_void_p,)
        user32.UnhookWindowsHookEx.restype = wintypes.BOOL
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.PostThreadMessageW.argtypes = (wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._tid = kernel32.GetCurrentThreadId()

        def low_level_proc(nCode, wParam, lParam):
            if nCode >= 0 and self.running:
                kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if not (kb.flags & LLKHF_INJECTED):
                    vk = int(kb.vkCode)
                    if vk != 0x7A:  # Keep F11 local for fullscreen toggle
                        try:
                            fg = user32.GetForegroundWindow()
                            hwnd = self.get_hwnd()
                            if fg and hwnd and fg == hwnd and self.is_active():
                                if wParam in (WM_KEYDOWN, WM_SYSKEYDOWN, WM_KEYUP, WM_SYSKEYUP):
                                    down = wParam in (WM_KEYDOWN, WM_SYSKEYDOWN)
                                    scan = int(kb.scanCode)
                                    ext = bool(kb.flags & LLKHF_EXTENDED)
                                    self._q.put((vk, scan, ext, down))
                                    return 1
                        except Exception:
                            pass
            return user32.CallNextHookEx(self._hook, nCode, wParam, lParam)

        self._proc_ref = HOOKPROC(low_level_proc)
        self._hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._proc_ref, None, 0)
        if not self._hook:
            self.running = False
            return

        msg = wintypes.MSG()
        while self.running and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        if self._hook:
            user32.UnhookWindowsHookEx(self._hook)
            self._hook = None


# Backwards compatibility alias
platform_api = sys.modules[__name__]
