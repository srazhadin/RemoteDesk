"""Native Windows OpenGL GPU video viewport via ctypes (zero external dependencies)."""
import ctypes
from ctypes import wintypes
import sys

import numpy as np

HAS_GL = (sys.platform == "win32")

if HAS_GL:
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    opengl32 = ctypes.windll.opengl32

    HGLRC = ctypes.c_void_p

    class PIXELFORMATDESCRIPTOR(ctypes.Structure):
        _fields_ = [
            ("nSize", wintypes.WORD),
            ("nVersion", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("iPixelType", ctypes.c_ubyte),
            ("cColorBits", ctypes.c_ubyte),
            ("cRedBits", ctypes.c_ubyte),
            ("cRedShift", ctypes.c_ubyte),
            ("cGreenBits", ctypes.c_ubyte),
            ("cGreenShift", ctypes.c_ubyte),
            ("cBlueBits", ctypes.c_ubyte),
            ("cBlueShift", ctypes.c_ubyte),
            ("cAlphaBits", ctypes.c_ubyte),
            ("cAlphaShift", ctypes.c_ubyte),
            ("cAccumBits", ctypes.c_ubyte),
            ("cAccumRedBits", ctypes.c_ubyte),
            ("cAccumGreenBits", ctypes.c_ubyte),
            ("cAccumBlueBits", ctypes.c_ubyte),
            ("cAccumAlphaBits", ctypes.c_ubyte),
            ("cDepthBits", ctypes.c_ubyte),
            ("cStencilBits", ctypes.c_ubyte),
            ("cAuxBuffers", ctypes.c_ubyte),
            ("iLayerType", ctypes.c_ubyte),
            ("bReserved", ctypes.c_ubyte),
            ("dwLayerMask", wintypes.DWORD),
            ("dwVisibleMask", wintypes.DWORD),
            ("dwDamageMask", wintypes.DWORD),
        ]

    # Explicit 64-bit-safe argtypes / restype for Win32 & WGL
    user32.GetDC.argtypes = (wintypes.HWND,)
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = (wintypes.HWND, wintypes.HDC)
    user32.ReleaseDC.restype = ctypes.c_int

    gdi32.ChoosePixelFormat.argtypes = (wintypes.HDC, ctypes.POINTER(PIXELFORMATDESCRIPTOR))
    gdi32.ChoosePixelFormat.restype = ctypes.c_int
    gdi32.SetPixelFormat.argtypes = (wintypes.HDC, ctypes.c_int, ctypes.POINTER(PIXELFORMATDESCRIPTOR))
    gdi32.SetPixelFormat.restype = wintypes.BOOL
    gdi32.SwapBuffers.argtypes = (wintypes.HDC,)
    gdi32.SwapBuffers.restype = wintypes.BOOL

    opengl32.wglCreateContext.argtypes = (wintypes.HDC,)
    opengl32.wglCreateContext.restype = HGLRC
    opengl32.wglDeleteContext.argtypes = (HGLRC,)
    opengl32.wglDeleteContext.restype = wintypes.BOOL
    opengl32.wglMakeCurrent.argtypes = (wintypes.HDC, HGLRC)
    opengl32.wglMakeCurrent.restype = wintypes.BOOL
    opengl32.wglGetProcAddress.argtypes = (ctypes.c_char_p,)
    opengl32.wglGetProcAddress.restype = ctypes.c_void_p

    # OpenGL 1.1 core functions
    GLenum = ctypes.c_uint
    GLint = ctypes.c_int
    GLuint = ctypes.c_uint
    GLsizei = ctypes.c_int
    GLfloat = ctypes.c_float
    GLdouble = ctypes.c_double

    opengl32.glGetString.argtypes = (GLenum,)
    opengl32.glGetString.restype = ctypes.c_char_p
    opengl32.glViewport.argtypes = (GLint, GLint, GLsizei, GLsizei)
    opengl32.glViewport.restype = None
    opengl32.glMatrixMode.argtypes = (GLenum,)
    opengl32.glMatrixMode.restype = None
    opengl32.glLoadIdentity.argtypes = ()
    opengl32.glLoadIdentity.restype = None
    opengl32.glOrtho.argtypes = (GLdouble, GLdouble, GLdouble, GLdouble, GLdouble, GLdouble)
    opengl32.glOrtho.restype = None
    opengl32.glClearColor.argtypes = (GLfloat, GLfloat, GLfloat, GLfloat)
    opengl32.glClearColor.restype = None
    opengl32.glClear.argtypes = (GLenum,)
    opengl32.glClear.restype = None
    opengl32.glEnable.argtypes = (GLenum,)
    opengl32.glEnable.restype = None
    opengl32.glDisable.argtypes = (GLenum,)
    opengl32.glDisable.restype = None
    opengl32.glGenTextures.argtypes = (GLsizei, ctypes.POINTER(GLuint))
    opengl32.glGenTextures.restype = None
    opengl32.glDeleteTextures.argtypes = (GLsizei, ctypes.POINTER(GLuint))
    opengl32.glDeleteTextures.restype = None
    opengl32.glBindTexture.argtypes = (GLenum, GLuint)
    opengl32.glBindTexture.restype = None
    opengl32.glTexParameteri.argtypes = (GLenum, GLenum, GLint)
    opengl32.glTexParameteri.restype = None
    opengl32.glPixelStorei.argtypes = (GLenum, GLint)
    opengl32.glPixelStorei.restype = None
    opengl32.glTexImage2D.argtypes = (GLenum, GLint, GLint, GLsizei, GLsizei, GLint, GLenum, GLenum, ctypes.c_void_p)
    opengl32.glTexImage2D.restype = None
    opengl32.glTexSubImage2D.argtypes = (GLenum, GLint, GLint, GLint, GLsizei, GLsizei, GLenum, GLenum, ctypes.c_void_p)
    opengl32.glTexSubImage2D.restype = None
    opengl32.glBegin.argtypes = (GLenum,)
    opengl32.glBegin.restype = None
    opengl32.glEnd.argtypes = ()
    opengl32.glEnd.restype = None
    opengl32.glTexCoord2f.argtypes = (GLfloat, GLfloat)
    opengl32.glTexCoord2f.restype = None
    opengl32.glVertex2f.argtypes = (GLfloat, GLfloat)
    opengl32.glVertex2f.restype = None
    opengl32.glColor3f.argtypes = (GLfloat, GLfloat, GLfloat)
    opengl32.glColor3f.restype = None

    # Constants
    PFD_FLAGS = 0x00000004 | 0x00000020 | 0x00000001  # DRAW_TO_WINDOW | SUPPORT_OPENGL | DOUBLEBUFFER
    GL_COLOR_BUFFER_BIT = 0x00004000
    GL_TEXTURE_2D = 0x0DE1
    GL_TEXTURE_MAG_FILTER = 0x2800
    GL_TEXTURE_MIN_FILTER = 0x2801
    GL_TEXTURE_WRAP_S = 0x2802
    GL_TEXTURE_WRAP_T = 0x2803
    GL_LINEAR = 0x2601
    GL_CLAMP_TO_EDGE = 0x812F
    GL_UNPACK_ALIGNMENT = 0x0CF5
    GL_RGB = 0x1907
    GL_UNSIGNED_BYTE = 0x1401
    GL_PROJECTION = 0x1701
    GL_MODELVIEW = 0x1700
    GL_QUADS = 0x0007
    GL_RENDERER = 0x1F01


class GLVideoView:
    """Hardware-accelerated OpenGL texture viewport embedded in a Tkinter Frame."""

    def __init__(self, widget):
        self.widget = widget
        self.is_ready = False
        self.renderer_name = ""
        self._tried_init = False
        self._hwnd = None
        self._hdc = None
        self._hglrc = None
        self._tex_id = None
        self._tex_w = 0
        self._tex_h = 0

    def init(self):
        if not HAS_GL or self._tried_init:
            return self.is_ready
        self._tried_init = True
        try:
            hwnd = self.widget.winfo_id()
            if not hwnd:
                self._tried_init = False
                return False
            hdc = user32.GetDC(hwnd)
            if not hdc:
                return False
            pfd = PIXELFORMATDESCRIPTOR()
            pfd.nSize = ctypes.sizeof(PIXELFORMATDESCRIPTOR)
            pfd.nVersion = 1
            pfd.dwFlags = PFD_FLAGS
            pfd.iPixelType = 0  # PFD_TYPE_RGBA
            pfd.cColorBits = 24
            pfd.cDepthBits = 0
            pfd.iLayerType = 0  # PFD_MAIN_PLANE

            pf = gdi32.ChoosePixelFormat(hdc, ctypes.byref(pfd))
            if not pf or not gdi32.SetPixelFormat(hdc, pf, ctypes.byref(pfd)):
                user32.ReleaseDC(hwnd, hdc)
                return False

            hglrc = opengl32.wglCreateContext(hdc)
            if not hglrc or not opengl32.wglMakeCurrent(hdc, hglrc):
                if hglrc:
                    opengl32.wglDeleteContext(hglrc)
                user32.ReleaseDC(hwnd, hdc)
                return False

            # Disable VSync if extension is available so SwapBuffers doesn't cap at 60 Hz
            try:
                addr = opengl32.wglGetProcAddress(b"wglSwapIntervalEXT")
                if addr:
                    swap_fn = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_int)(addr)
                    swap_fn(0)
            except Exception:
                pass

            raw_ren = opengl32.glGetString(GL_RENDERER)
            self.renderer_name = raw_ren.decode("utf-8", errors="ignore") if raw_ren else "OpenGL"

            tex = GLuint(0)
            opengl32.glGenTextures(1, ctypes.byref(tex))
            opengl32.glBindTexture(GL_TEXTURE_2D, tex.value)
            opengl32.glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR)
            opengl32.glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR)
            opengl32.glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE)
            opengl32.glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE)
            opengl32.glPixelStorei(GL_UNPACK_ALIGNMENT, 1)

            self._hwnd = hwnd
            self._hdc = hdc
            self._hglrc = hglrc
            self._tex_id = tex.value
            self.is_ready = True
            return True
        except Exception:
            self.destroy()
            return False

    def render(self, rgb, cw, ch, ox, oy, dw, dh):
        if not HAS_GL or rgb is None:
            return False
        if not self.is_ready:
            if not self.init():
                return False
        try:
            if not opengl32.wglMakeCurrent(self._hdc, self._hglrc):
                return False
            arr = np.ascontiguousarray(rgb, dtype=np.uint8)
            fh, fw = arr.shape[:2]

            opengl32.glBindTexture(GL_TEXTURE_2D, self._tex_id)
            ptr = arr.ctypes.data_as(ctypes.c_void_p)
            if fw != self._tex_w or fh != self._tex_h:
                opengl32.glTexImage2D(GL_TEXTURE_2D, 0, GL_RGB, fw, fh, 0, GL_RGB, GL_UNSIGNED_BYTE, ptr)
                self._tex_w = fw
                self._tex_h = fh
            else:
                opengl32.glTexSubImage2D(GL_TEXTURE_2D, 0, 0, 0, fw, fh, GL_RGB, GL_UNSIGNED_BYTE, ptr)

            opengl32.glViewport(0, 0, max(1, int(cw)), max(1, int(ch)))
            opengl32.glMatrixMode(GL_PROJECTION)
            opengl32.glLoadIdentity()
            opengl32.glOrtho(0.0, float(max(1, cw)), float(max(1, ch)), 0.0, -1.0, 1.0)
            opengl32.glMatrixMode(GL_MODELVIEW)
            opengl32.glLoadIdentity()

            opengl32.glClearColor(0.0, 0.0, 0.0, 1.0)
            opengl32.glClear(GL_COLOR_BUFFER_BIT)
            opengl32.glEnable(GL_TEXTURE_2D)
            opengl32.glColor3f(1.0, 1.0, 1.0)

            x0, y0 = float(ox), float(oy)
            x1, y1 = float(ox + dw), float(oy + dh)
            opengl32.glBegin(GL_QUADS)
            opengl32.glTexCoord2f(0.0, 0.0)
            opengl32.glVertex2f(x0, y0)
            opengl32.glTexCoord2f(1.0, 0.0)
            opengl32.glVertex2f(x1, y0)
            opengl32.glTexCoord2f(1.0, 1.0)
            opengl32.glVertex2f(x1, y1)
            opengl32.glTexCoord2f(0.0, 1.0)
            opengl32.glVertex2f(x0, y1)
            opengl32.glEnd()

            opengl32.glDisable(GL_TEXTURE_2D)
            gdi32.SwapBuffers(self._hdc)
            return True
        except Exception:
            return False

    def destroy(self):
        self.is_ready = False
        if not HAS_GL:
            return
        try:
            if self._hdc and self._hglrc:
                opengl32.wglMakeCurrent(self._hdc, self._hglrc)
                if self._tex_id:
                    tex = GLuint(self._tex_id)
                    opengl32.glDeleteTextures(1, ctypes.byref(tex))
                opengl32.wglMakeCurrent(None, None)
        except Exception:
            pass
        try:
            if self._hglrc:
                opengl32.wglDeleteContext(self._hglrc)
        except Exception:
            pass
        try:
            if self._hwnd and self._hdc:
                user32.ReleaseDC(self._hwnd, self._hdc)
        except Exception:
            pass
        self._tex_id = None
        self._hglrc = None
        self._hdc = None
        self._hwnd = None
        self._tex_w = 0
        self._tex_h = 0
