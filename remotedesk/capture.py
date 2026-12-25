"""High-performance screen capture with parallel tile compression and up to 60 FPS."""
from concurrent.futures import ThreadPoolExecutor
import io
import math
import os
import struct

import mss
import numpy as np
from PIL import Image

from . import winapi

TILE = 64
FRAME_HDR = struct.Struct(">IHHffH")
TILE_HDR = struct.Struct(">HHHHI")

QUALITY_PRESETS = {
    # name: (jpeg quality, scale, max fps)
    "best": (85, 1.0, 45),
    "balanced": (72, 1.0, 60),
    "speed": (58, 0.85, 60),
    "ultra": (45, 0.70, 60),
}


class ScreenEncoder:
    """Must be created and used from a single thread (mss requirement)."""

    def __init__(self):
        self.sct = mss.mss()
        self.monitor_index = 1
        self.quality, self.scale, self.fps = QUALITY_PRESETS["balanced"]
        self.prev_u32 = None
        self.prev_cursor = (-1.0, -1.0)
        self.prev_geom = None
        self.force_full = True
        self.pool = ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 2))

    def monitors(self):
        out = []
        for i, m in enumerate(self.sct.monitors[1:], start=1):
            out.append({"index": i, "left": m["left"], "top": m["top"],
                        "width": m["width"], "height": m["height"]})
        return out

    def set_monitor(self, index):
        if 1 <= index < len(self.sct.monitors):
            self.monitor_index = index
            self.prev_u32 = None
            self.force_full = True

    def set_quality(self, preset):
        if preset in QUALITY_PRESETS:
            self.quality, self.scale, self.fps = QUALITY_PRESETS[preset]
            self.prev_u32 = None
            self.force_full = True

    def current_monitor(self):
        if self.monitor_index >= len(self.sct.monitors):
            self.monitor_index = 1
        return self.sct.monitors[self.monitor_index]

    def _encode(self, img, box):
        buf = io.BytesIO()
        cropped = img.crop(box)
        cropped.save(buf, "JPEG", quality=self.quality, optimize=False, subsampling=2)
        return buf.getvalue()

    def grab(self, seq):
        """Returns frame bytes, or None when nothing changed."""
        mon = self.current_monitor()
        shot = self.sct.grab(mon)
        raw_w, raw_h = shot.size

        # Detect resolution change on host dynamically
        cur_geom = (mon["width"], mon["height"])
        if cur_geom != self.prev_geom:
            self.prev_geom = cur_geom
            self.prev_u32 = None
            self.force_full = True

        if self.scale != 1.0:
            fw = max(16, int(raw_w * self.scale))
            fh = max(16, int(raw_h * self.scale))
        else:
            fw, fh = raw_w, raw_h

        cx, cy = winapi.cursor_pos()
        ncx = (cx - mon["left"]) / mon["width"]
        ncy = (cy - mon["top"]) / mon["height"]
        if not (0 <= ncx <= 1 and 0 <= ncy <= 1):
            ncx = ncy = -1.0

        raw_u32 = np.frombuffer(shot.bgra, dtype=np.uint32).reshape(raw_h, raw_w)
        rects = []
        if self.force_full or self.prev_u32 is None or self.prev_u32.shape != raw_u32.shape:
            rects = [(0, 0, fw, fh)]
            self.force_full = False
        else:
            diff_small = raw_u32[::2, ::2] != self.prev_u32[::2, ::2]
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

        self.prev_u32 = raw_u32.copy()
        self.prev_cursor = (ncx, ncy)

        img = Image.frombuffer("RGB", shot.size, shot.bgra, "raw", "BGRX", 0, 1)
        if self.scale != 1.0:
            img = img.resize((fw, fh), Image.BILINEAR)

        if rects == [(0, 0, fw, fh)] and fh >= 256:
            step = fh // 4
            rects = [(0, 0, fw, step), (0, step, fw, step * 2),
                     (0, step * 2, fw, step * 3), (0, step * 3, fw, fh)]

        parts = [FRAME_HDR.pack(seq, fw, fh, ncx, ncy, len(rects))]

        if len(rects) > 1:
            # Parallel JPEG compression across multiple CPU cores
            encoded_data = list(self.pool.map(lambda r: (r, self._encode(img, r)), rects))
            for (x0, y0, x1, y1), data in encoded_data:
                parts.append(TILE_HDR.pack(x0, y0, x1 - x0, y1 - y0, len(data)))
                parts.append(data)
        else:
            for (x0, y0, x1, y1) in rects:
                data = self._encode(img, (x0, y0, x1, y1))
                parts.append(TILE_HDR.pack(x0, y0, x1 - x0, y1 - y0, len(data)))
                parts.append(data)

        return b"".join(parts)

    def close(self):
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
