"""High-performance screen capture: H.264 zero-latency (PyAV) + DXGI (144 FPS) + parallel OpenCV JPEG fallback."""
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
import io
import math
import os
import struct
import sys
import time

import mss
import numpy as np
from PIL import Image

from . import winapi

try:
    import cv2
    HAS_CV2 = True
except ImportError:
    HAS_CV2 = False

try:
    import av
    HAS_AV = True
except ImportError:
    HAS_AV = False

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
H264_HDR = struct.Struct(">IHHffB")

QUALITY_PRESETS = {
    # name: (jpeg_q, scale, max_fps, h264_bitrate_kbps, h264_crf)
    "auto": (72, 1.0, 120, 4500, 24),
    "best": (86, 1.0, 60, 8000, 18),
    "balanced": (72, 1.0, 120, 4000, 24),
    "speed": (62, 1.0, 144, 2500, 28),
    "ultra": (50, 0.85, 144, 1500, 31),
}


class _BaseCapture:
    """Shared DXGI Desktop Duplication + mss capture base."""

    def __init__(self):
        self.sct = mss.mss()
        self.monitor_index = 1
        self.preset = "auto"
        self.quality, self.scale, self.fps, self.bitrate_kbps, self.crf = QUALITY_PRESETS["auto"]
        self.prev_bgr = None
        self.prev_cursor = (-1.0, -1.0)
        self.prev_geom = None
        self.force_full = True
        self.cam = None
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
            self.preset = preset
            self.quality, self.scale, self.fps, self.bitrate_kbps, self.crf = QUALITY_PRESETS[preset]
            self.prev_bgr = None
            self.force_full = True
            self._start_dxcam()

    def current_monitor(self):
        if self.monitor_index >= len(self.sct.monitors):
            self.monitor_index = 1
        return self.sct.monitors[self.monitor_index]

    def _grab_raw_bgr(self):
        mon = self.current_monitor()
        if self.cam is not None:
            try:
                bgr = self.cam.get_latest_frame()
            except Exception:
                self._stop_dxcam()
                bgr = None
            return mon, bgr
        shot = self.sct.grab(mon)
        bgr = np.frombuffer(shot.bgra, dtype=np.uint8).reshape(shot.height, shot.width, 4)[:, :, :3]
        return mon, bgr

    def _cursor_norm(self, mon):
        cx, cy = winapi.cursor_pos()
        ncx = (cx - mon["left"]) / max(1, mon["width"])
        ncy = (cy - mon["top"]) / max(1, mon["height"])
        if not (0 <= ncx <= 1 and 0 <= ncy <= 1):
            return -1.0, -1.0
        return ncx, ncy

    def close(self):
        self._stop_dxcam()
        try:
            self.sct.close()
        except Exception:
            pass


class ScreenEncoder(_BaseCapture):
    """JPEG tile encoder fallback (used when PyAV is unavailable)."""

    def __init__(self):
        super().__init__()
        self.pool = ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 2))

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
        mon, bgr = self._grab_raw_bgr()
        if bgr is None:
            return None

        raw_h, raw_w = bgr.shape[:2]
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

        ncx, ncy = self._cursor_norm(mon)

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
        super().close()
        try:
            self.pool.shutdown(wait=False)
        except Exception:
            pass


class H264Encoder(_BaseCapture):
    """Zero-latency libx264 encoder with Adaptive Bitrate (ABR) like AnyDesk DeskRT."""

    ABR_TIERS = (
        # (scale, fps, bitrate_kbps, crf)
        (1.0, 120, 7000, 21),   # 0: LAN (<20 ms)
        (1.0, 60, 3500, 24),    # 1: Fast WAN (<70 ms)
        (0.85, 45, 1800, 27),   # 2: Medium WAN (<150 ms)
        (0.70, 30, 900, 30),    # 3: Slow WAN / 4G (>=150 ms)
    )

    def __init__(self, hw_accel=True):
        super().__init__()
        self.hw_accel = bool(hw_accel)
        self.encoder_name = "CPU"
        self._enc = None
        self._enc_size = None
        self._pts = 0
        self._abr_tier = 0
        self._last_abr = 0.0

    def _close_codec(self):
        if self._enc is not None:
            try:
                self._enc.close()
            except Exception:
                pass
            self._enc = None
            self._enc_size = None

    def _open_codec(self, w, h):
        self._close_codec()
        candidates = []
        if self.hw_accel:
            candidates.extend([
                ("h264_nvenc", "NVENC", {"preset": "p1", "tune": "ull", "zerolatency": "1", "delay": "0"}),
                ("h264_amf", "AMF", {"usage": "ultralowlatency", "quality": "speed"}),
                ("h264_qsv", "QSV", {"preset": "veryfast"}),
            ])
        candidates.append(("libx264", "CPU", {
            "preset": "ultrafast",
            "tune": "zerolatency",
            "crf": str(self.crf),
            "threads": "auto",
        }))
        tb = Fraction(1, max(1, min(144, self.fps)))
        for codec_name, label, opts in candidates:
            try:
                enc = av.CodecContext.create(codec_name, "w")
                enc.width = w
                enc.height = h
                enc.pix_fmt = "yuv420p"
                enc.time_base = tb
                enc.bit_rate = self.bitrate_kbps * 1000
                enc.gop_size = 120
                enc.max_b_frames = 0
                enc.options = dict(opts)
                enc.open()
                self._enc = enc
                self._enc_size = (w, h)
                self._pts = 0
                self.encoder_name = label
                return
            except Exception:
                continue
        raise RuntimeError("Не удалось инициализировать H.264 кодек")

    def set_quality(self, preset):
        super().set_quality(preset)
        self._close_codec()

    def set_monitor(self, index):
        super().set_monitor(index)
        self._close_codec()

    def adapt_network(self, rtt_ms, inflight):
        """Dynamically adjust bitrate, scale and FPS in 'auto' mode."""
        if self.preset != "auto":
            return
        now = time.time()
        if now - self._last_abr < 3.0:
            return
        if rtt_ms >= 150 or inflight >= 4:
            target = 3
        elif rtt_ms >= 70 or inflight >= 3:
            target = 2
        elif rtt_ms >= 20:
            target = 1
        else:
            target = 0
        if target != self._abr_tier:
            # Step down fast on congestion, step up gradually
            self._abr_tier = target if target > self._abr_tier else self._abr_tier - 1
            self._last_abr = now
            sc, fps, br, crf = self.ABR_TIERS[self._abr_tier]
            self.scale, self.fps, self.bitrate_kbps, self.crf = sc, fps, br, crf
            self.prev_bgr = None
            self.force_full = True
            self._close_codec()
            self._start_dxcam()

    def grab(self, seq):
        """Returns H264_HDR + NAL bytes, or None when nothing changed."""
        mon, bgr = self._grab_raw_bgr()
        if bgr is None:
            return None

        raw_h, raw_w = bgr.shape[:2]
        cur_geom = (raw_w, raw_h)
        if cur_geom != self.prev_geom:
            self.prev_geom = cur_geom
            self.prev_bgr = None
            self.force_full = True

        fw = max(16, int(raw_w * self.scale) & ~1)
        fh = max(16, int(raw_h * self.scale) & ~1)
        ncx, ncy = self._cursor_norm(mon)

        if not self.force_full and self.prev_bgr is not None and self.prev_bgr.shape == bgr.shape and self._enc_size == (fw, fh):
            a = bgr[::2, ::2]
            b = self.prev_bgr[::2, ::2]
            changed = ((a[:, :, 0] != b[:, :, 0]) | (a[:, :, 1] != b[:, :, 1]) | (a[:, :, 2] != b[:, :, 2])).any()
            if not changed:
                if (ncx, ncy) == self.prev_cursor:
                    return None
                self.prev_cursor = (ncx, ncy)
                return H264_HDR.pack(seq, fw, fh, ncx, ncy, 0)

        need_keyframe = self.force_full or self._enc is None or self._enc_size != (fw, fh)
        if self._enc is None or self._enc_size != (fw, fh):
            self._open_codec(fw, fh)
        self.force_full = False

        self.prev_bgr = bgr.copy()
        self.prev_cursor = (ncx, ncy)

        if (fw, fh) != (raw_w, raw_h):
            if HAS_CV2:
                out_bgr = cv2.resize(bgr, (fw, fh), interpolation=cv2.INTER_LINEAR)
            else:
                out_bgr = np.asarray(Image.fromarray(bgr[:, :, ::-1]).resize((fw, fh), Image.BILINEAR))[:, :, ::-1]
        else:
            out_bgr = np.ascontiguousarray(bgr)

        vf = av.VideoFrame.from_ndarray(out_bgr, format="bgr24")
        vf.pts = self._pts
        self._pts += 1
        if need_keyframe:
            try:
                vf.pict_type = av.video.frame.PictureType.I
            except Exception:
                pass

        try:
            pkts = self._enc.encode(vf)
        except Exception:
            if self.encoder_name != "CPU":
                self.hw_accel = False
                self._open_codec(fw, fh)
                vf.pts = 0
                self._pts = 1
                pkts = self._enc.encode(vf)
            else:
                raise
        data = b"".join(bytes(p) for p in pkts)
        if not data:
            return None
        return H264_HDR.pack(seq, fw, fh, ncx, ncy, 1) + data

    def close(self):
        self._close_codec()
        super().close()


class H264Decoder:
    """Zero-latency H.264 decoder for the viewer side."""

    def __init__(self):
        self._dec = av.CodecContext.create("h264", "r")
        self._dec.open()

    def decode(self, payload):
        """Returns (seq, fw, fh, cx, cy, rgb_ndarray_or_None)."""
        seq, fw, fh, cx, cy, flags = H264_HDR.unpack_from(payload, 0)
        if flags == 0:
            return seq, fw, fh, cx, cy, None
        nal = payload[H264_HDR.size:]
        if not nal:
            return seq, fw, fh, cx, cy, None
        frames = self._dec.decode(av.Packet(nal))
        if not frames:
            return seq, fw, fh, cx, cy, None
        rgb = frames[-1].to_ndarray(format="rgb24")
        return seq, fw, fh, cx, cy, rgb

    def close(self):
        try:
            self._dec.close()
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
