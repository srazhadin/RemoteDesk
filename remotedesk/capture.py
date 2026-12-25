"""High-performance screen capture: DXGI Desktop Duplication (up to 144 FPS) + parallel OpenCV JPEG."""
from concurrent.futures import ThreadPoolExecutor
import io
import math
import os
import struct
import sys

import mss
import numpy as np
from PIL import Image

from . import winapi

try:
    import cv2
    HAS_CV2 = True
except ImportError:
    HAS_CV2 = False

HAS_DXCAM = False
if sys.platform == "win32":
    try:
        import dxcam
        HAS_DXCAM = True
    except ImportError:
        HAS_DXCAM = False

TILE = 64
FRAME_HDR = struct.Struct(">IHHffH")
TILE_HDR = struct.Struct(">HHHHI")

QUALITY_PRESETS = {
    # name: (jpeg quality, scale, max fps)
    "best": (86, 1.0, 60),
    "balanced": (72, 1.0, 120),
    "speed": (62, 1.0, 144),
    "ultra": (50, 0.85, 144),
}


class ScreenEncoder:
    """Captures monitor frames with DXGI (144 FPS) or mss fallback and encodes changed tiles in parallel."""

    def __init__(self):
        self.sct = mss.mss()
        self.monitor_index = 1
        self.quality, self.scale, self.fps = QUALITY_PRESETS["balanced"]
        self.prev_bgr = None
        self.prev_cursor = (-1.0, -1.0)
        self.prev_geom = None
        self.force_full = True
        self.cam = None
        self.pool = ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 2))
        self._start_dxcam()

    @property
    def using_dxcam(self):
        return self.cam is not None

    def _start_dxcam(self):
        if not HAS_DXCAM:
            return
        idx = max(0, self.monitor_index - 1)
        try:
            if self.cam is not None and getattr(self.cam, "output_idx", idx) == idx:
                self.cam.stop()
                self.cam.start(target_fps=self.fps, video_mode=True)
                return
            self._stop_dxcam()
            cam = dxcam.create(output_idx=idx, output_color="BGR")
            if cam is not None:
                if getattr(cam, "is_capturing", False):
                    cam.stop()
                cam.start(target_fps=self.fps, video_mode=True)
                self.cam = cam
        except Exception:
            self.cam = None

    def _stop_dxcam(self):
        if self.cam is not None:
            try:
                self.cam.stop()
            except Exception:
                pass
            self.cam = None

    def monitors(self):
        out = []
        for i, m in enumerate(self.sct.monitors[1:], start=1):
            out.append({"index": i, "left": m["left"], "top": m["top"],
                        "width": m["width"], "height": m["height"]})
        return out

    def set_monitor(self, index):
        if 1 <= index < len(self.sct.monitors):
            self.monitor_index = index
            self.prev_bgr = None
            self.force_full = True
            self._start_dxcam()

    def set_quality(self, preset):
        if preset in QUALITY_PRESETS:
            self.quality, self.scale, self.fps = QUALITY_PRESETS[preset]
            self.prev_bgr = None
            self.force_full = True
            self._start_dxcam()

    def current_monitor(self):
        if self.monitor_index >= len(self.sct.monitors):
            self.monitor_index = 1
        return self.sct.monitors[self.monitor_index]

    def _encode_cv(self, bgr, box):
        x0, y0, x1, y1 = box
        crop = bgr[y0:y1, x0:x1]
        ok, buf = cv2.imencode(".jpg", crop, [int(cv2.IMWRITE_JPEG_QUALITY), self.quality])
        return buf.tobytes() if ok else b""

    def _encode_pil(self, img, box):
        buf = io.BytesIO()
        img.crop(box).save(buf, "JPEG", quality=self.quality, optimize=False, subsampling=2)
        return buf.getvalue()

    def grab(self, seq):
        """Returns frame bytes, or None when nothing changed."""
        mon = self.current_monitor()
        bgr = None
        if self.cam is not None:
            try:
                bgr = self.cam.get_latest_frame()
            except Exception:
                self._stop_dxcam()
                bgr = None
            if bgr is None:
                return None
        else:
            shot = self.sct.grab(mon)
            bgr = np.frombuffer(shot.bgra, dtype=np.uint8).reshape(shot.height, shot.width, 4)[:, :, :3]

        raw_h, raw_w = bgr.shape[:2]

        # Detect resolution change on host dynamically
        cur_geom = (raw_w, raw_h)
        if cur_geom != self.prev_geom:
            self.prev_geom = cur_geom
            self.prev_bgr = None
            self.force_full = True

        if self.scale != 1.0:
            fw = max(16, int(raw_w * self.scale))
            fh = max(16, int(raw_h * self.scale))
        else:
            fw, fh = raw_w, raw_h

        cx, cy = winapi.cursor_pos()
        ncx = (cx - mon["left"]) / max(1, mon["width"])
        ncy = (cy - mon["top"]) / max(1, mon["height"])
        if not (0 <= ncx <= 1 and 0 <= ncy <= 1):
            ncx = ncy = -1.0

        rects = []
        if self.force_full or self.prev_bgr is None or self.prev_bgr.shape != bgr.shape:
            rects = [(0, 0, fw, fh)]
            self.force_full = False
        else:
            a = bgr[::2, ::2]
            b = self.prev_bgr[::2, ::2]
            diff_small = (a[:, :, 0] != b[:, :, 0]) | (a[:, :, 1] != b[:, :, 1]) | (a[:, :, 2] != b[:, :, 2])
            if not diff_small.any():
                if (ncx, ncy) == self.prev_cursor:
                    return None
                self.prev_cursor = (ncx, ncy)
                return FRAME_HDR.pack(seq, fw, fh, ncx, ncy, 0)

            stile = TILE // 2
            sh, sw = diff_small.shape
            nh, nw = -(-sh // stile), -(-sw // stile)
            padded = np.zeros((nh * stile, nw * stile), dtype=bool)
            padded[:sh, :sw] = diff_small
            tiles = padded.reshape(nh, stile, nw, stile).any(axis=(1, 3))
            count = int(tiles.sum())
            if count > nh * nw * 0.55:
                rects = [(0, 0, fw, fh)]
            else:
                sx = fw / raw_w
                sy = fh / raw_h
                for ty in range(nh):
                    row = tiles[ty]
                    tx = 0
                    while tx < nw:
                        if row[tx]:
                            start = tx
                            while tx < nw and row[tx]:
                                tx += 1
                            x0 = min(fw, int(start * TILE * sx))
                            y0 = min(fh, int(ty * TILE * sy))
                            x1 = min(fw, int(math.ceil(tx * TILE * sx)))
                            y1 = min(fh, int(math.ceil((ty + 1) * TILE * sy)))
                            if x1 > x0 and y1 > y0:
                                rects.append((x0, y0, x1, y1))
                        else:
                            tx += 1
                rects = _merge_vertical(rects)
                if len(rects) > 16 or not rects:
                    rects = [(0, 0, fw, fh)]

        self.prev_bgr = bgr.copy()
        self.prev_cursor = (ncx, ncy)

        if self.scale != 1.0:
            if HAS_CV2:
                out_bgr = cv2.resize(bgr, (fw, fh), interpolation=cv2.INTER_LINEAR)
            else:
                rgb = Image.fromarray(bgr[:, :, ::-1])
                out_bgr = np.asarray(rgb.resize((fw, fh), Image.BILINEAR))[:, :, ::-1]
        else:
            out_bgr = bgr

        if rects == [(0, 0, fw, fh)] and fh >= 256:
            step = fh // 4
            rects = [(0, 0, fw, step), (0, step, fw, step * 2),
                     (0, step * 2, fw, step * 3), (0, step * 3, fw, fh)]

        parts = [FRAME_HDR.pack(seq, fw, fh, ncx, ncy, len(rects))]

        if HAS_CV2:
            if len(rects) > 1:
                encoded_data = list(self.pool.map(lambda r: (r, self._encode_cv(out_bgr, r)), rects))
            else:
                encoded_data = [(r, self._encode_cv(out_bgr, r)) for r in rects]
        else:
            img = Image.fromarray(out_bgr[:, :, ::-1])
            if len(rects) > 1:
                encoded_data = list(self.pool.map(lambda r: (r, self._encode_pil(img, r)), rects))
            else:
                encoded_data = [(r, self._encode_pil(img, r)) for r in rects]

        for (x0, y0, x1, y1), data in encoded_data:
            parts.append(TILE_HDR.pack(x0, y0, x1 - x0, y1 - y0, len(data)))
            parts.append(data)

        return b"".join(parts)

    def close(self):
        self._stop_dxcam()
        try:
            self.pool.shutdown(wait=False)
            self.sct.close()
        except Exception:
            pass


def _merge_vertical(rects):
    """Merge rectangles with identical x-range that touch vertically."""
    merged = []
    open_by_x = {}
    for r in rects:
        key = (r[0], r[2])
        prev = open_by_x.get(key)
        if prev is not None and merged[prev][3] == r[1]:
            x0, y0, x1, _ = merged[prev]
            merged[prev] = (x0, y0, x1, r[3])
        else:
            open_by_x[key] = len(merged)
            merged.append(r)
    return merged


def decode_frame(payload):
    """Returns (seq, fw, fh, cx, cy, [(x, y, w, h, jpeg_bytes), ...])."""
    seq, fw, fh, cx, cy, n = FRAME_HDR.unpack_from(payload, 0)
    off = FRAME_HDR.size
    tiles = []
    for _ in range(n):
        x, y, w, h, ln = TILE_HDR.unpack_from(payload, off)
        off += TILE_HDR.size
        tiles.append((x, y, w, h, payload[off:off + ln]))
        off += ln
    return seq, fw, fh, cx, cy, tiles
