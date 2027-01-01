# -*- coding: utf-8 -*-
"""浏览器内远程桌面控制后端。

思路参考 https://github.com/orange0cat/remote-desktop（截屏 + 鼠标键盘注入），
但改为纯 Web：截图通过 WebSocket 推送到浏览器 canvas，鼠标/键盘事件通过同一条
WebSocket 回传并在服务端注入到系统。

依赖策略：
  - Windows：屏幕采集使用 GDI（StretchBlt + GetDIBits，纯 ctypes），鼠标键盘注入
    使用 SendInput（纯 ctypes）；PNG 编码使用标准库 zlib。零第三方依赖。
  - macOS / Linux：优先使用 Pillow（ImageGrab，JPEG）；没有 Pillow 时依次尝试
    screencapture / grim / ImageMagick import / scrot / gnome-screenshot。
    输入注入：Linux 使用 xdotool，macOS 使用 Quartz CGEvent（需要辅助功能授权）。
"""
import base64
import ctypes
import hashlib
import http.client
import http.server
import io
import json
import os
import platform
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from urllib.parse import parse_qs, urlparse

IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

DEFAULT_SCALE = 0.5
DEFAULT_FPS = 15
MAX_FPS = 30
MIN_SCALE = 0.2
MAX_SCALE = 1.0

# ----------------------------------------------------------------------------
# 通用工具
# ----------------------------------------------------------------------------


def _clamp(value, lo, hi, default):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return default
    if value != value:  # NaN
        return default
    return max(lo, min(hi, value))


def _run(argv, timeout=4):
    """运行外部命令，返回 (returncode, stdout_bytes, stderr_text)。"""
    try:
        proc = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout)
        return proc.returncode, proc.stdout, proc.stderr.decode("utf-8", "replace")
    except Exception as exc:
        return -1, b"", str(exc)


def has_graphical_session():
    if IS_WIN or IS_MAC:
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _default_monitor(w=1920, h=1080):
    return [{"index": 0, "name": "屏幕 1", "x": 0, "y": 0, "w": int(w), "h": int(h),
             "primary": True}]


def _normalize_monitors(items):
    if not items:
        return _default_monitor()
    items = sorted(items, key=lambda m: (m.get("x", 0), m.get("y", 0)))
    out = []
    for i, m in enumerate(items):
        item = dict(m)
        item["index"] = i
        item.setdefault("name", "屏幕 %d" % (i + 1))
        item.setdefault("x", 0)
        item.setdefault("y", 0)
        item["w"] = max(64, int(item.get("w") or 0))
        item["h"] = max(64, int(item.get("h") or 0))
        item["primary"] = bool(item.get("primary"))
        out.append(item)
    if not any(m["primary"] for m in out):
        out[0]["primary"] = True
    return out


# ----------------------------------------------------------------------------
# PNG 编码（纯标准库）
# ----------------------------------------------------------------------------


def bgra_to_rgb(raw, w, h):
    """32bpp BGRA（top-down）→ 24bpp RGB。使用步长切片在 C 层完成拷贝。"""
    n = w * h
    out = bytearray(n * 3)
    out[0::3] = raw[2:n * 4:4]
    out[1::3] = raw[1:n * 4:4]
    out[2::3] = raw[0:n * 4:4]
    return out


def png_encode_rgb(rgb, w, h, level=1):
    """把 RGB 像素编码为 PNG（filter 全部为 0，zlib 压缩）。"""
    row = w * 3
    stride = row + 1
    scan = bytearray(stride * h)
    mv = memoryview(scan)
    src = memoryview(rgb)
    for y in range(h):
        start = y * stride
        # scan[start] 默认已经是 0（filter None）
        mv[start + 1:start + stride] = src[y * row:(y + 1) * row]
    comp = zlib.compress(scan, level)

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", comp)
            + chunk(b"IEND", b""))


# ----------------------------------------------------------------------------
# 屏幕枚举
# ----------------------------------------------------------------------------

if IS_WIN:
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    def _dpi_aware():
        if getattr(_dpi_aware, "done", False):
            return
        _dpi_aware.done = True
        try:
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
            if not _user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                _user32.SetProcessDPIAware()
        except Exception:
            try:
                _user32.SetProcessDPIAware()
            except Exception:
                pass

    class _RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                    ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    class _MONITORINFOEXW(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_ulong), ("rcMonitor", _RECT),
                    ("rcWork", _RECT), ("dwFlags", ctypes.c_ulong),
                    ("szDevice", ctypes.c_wchar * 32)]

    _MONITORENUMPROC = ctypes.WINFUNCTYPE(
        ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.POINTER(_RECT), ctypes.c_void_p)

    def _monitors_win():
        _dpi_aware()
        found = []

        def _cb(hmon, hdc, lprect, lparam):
            try:
                info = _MONITORINFOEXW()
                info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
                if _user32.GetMonitorInfoW(ctypes.c_void_p(hmon), ctypes.byref(info)):
                    rc = info.rcMonitor
                    found.append({
                        "name": info.szDevice or ("屏幕 %d" % (len(found) + 1)),
                        "x": rc.left, "y": rc.top,
                        "w": rc.right - rc.left, "h": rc.bottom - rc.top,
                        "primary": bool(info.dwFlags & 0x1),
                    })
            except Exception:
                pass
            return 1

        try:
            cb = _MONITORENUMPROC(_cb)
            _user32.EnumDisplayMonitors(None, None, cb, 0)
        except Exception:
            pass
        if not found:
            try:
                w = _user32.GetSystemMetrics(0)
                h = _user32.GetSystemMetrics(1)
                if w > 0 and h > 0:
                    found.append({"name": "屏幕 1", "x": 0, "y": 0, "w": w, "h": h,
                                  "primary": True})
            except Exception:
                pass
        return _normalize_monitors(found)

    _user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _user32.GetMonitorInfoW.restype = wintypes.BOOL
    _user32.EnumDisplayMonitors.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                            _MONITORENUMPROC, ctypes.c_void_p]
    _user32.EnumDisplayMonitors.restype = wintypes.BOOL

    def list_monitors():
        return _monitors_win()

else:

    def _monitors_linux():
        found = []
        xrandr = shutil.which("xrandr")
        if xrandr and os.environ.get("DISPLAY"):
            code, out, _ = _run([xrandr, "--listmonitors"], timeout=3)
            if code == 0:
                text = out.decode("utf-8", "replace")
                for line in text.splitlines():
                    m = re.search(r"(\d+)/(\d+)x(\d+)/(\d+)([+-]\d+)([+-]\d+)", line)
                    if not m:
                        continue
                    w, h, x, y = int(m.group(1)), int(m.group(3)), int(m.group(5)), int(m.group(6))
                    pre = line[:m.start()]
                    name = line[m.end():].strip().split()[0] if line[m.end():].strip() else ""
                    found.append({"name": name or "屏幕 %d" % (len(found) + 1),
                                  "x": x, "y": y, "w": w, "h": h,
                                  "primary": "*" in pre})
        if not found and os.environ.get("DISPLAY"):
            xdpyinfo = shutil.which("xdpyinfo")
            if xdpyinfo:
                code, out, _ = _run([xdpyinfo], timeout=3)
                if code == 0:
                    m = re.search(r"dimensions:\s+(\d+)x(\d+)\s+pixels", out.decode("utf-8", "replace"))
                    if m:
                        found.append({"name": "屏幕 1", "x": 0, "y": 0,
                                      "w": int(m.group(1)), "h": int(m.group(2)),
                                      "primary": True})
        return _normalize_monitors(found)

    def _monitors_mac():
        found = []
        try:
            cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")

            class _CGPoint(ctypes.Structure):
                _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

            class _CGSize(ctypes.Structure):
                _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]

            class _CGRect(ctypes.Structure):
                _fields_ = [("origin", _CGPoint), ("size", _CGSize)]

            cg.CGGetActiveDisplayList.argtypes = [ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
                                                  ctypes.POINTER(ctypes.c_uint32)]
            cg.CGGetActiveDisplayList.restype = ctypes.c_int32
            cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
            cg.CGDisplayBounds.restype = _CGRect
            cg.CGDisplayIsMain.argtypes = [ctypes.c_uint32]
            cg.CGDisplayIsMain.restype = ctypes.c_bool
            ids = (ctypes.c_uint32 * 16)()
            cnt = ctypes.c_uint32(0)
            if cg.CGGetActiveDisplayList(16, ids, ctypes.byref(cnt)) == 0:
                for i in range(int(cnt.value)):
                    did = ids[i]
                    b = cg.CGDisplayBounds(did)
                    found.append({
                        "name": "内置显示器" if cg.CGDisplayIsMain(did) else "外接显示器",
                        "x": int(round(b.origin.x)), "y": int(round(b.origin.y)),
                        "w": int(round(b.size.width)), "h": int(round(b.size.height)),
                        "primary": bool(cg.CGDisplayIsMain(did)),
                    })
        except Exception:
            pass
        return _normalize_monitors(found)

    def list_monitors():
        if IS_MAC:
            return _monitors_mac()
        if IS_LINUX:
            return _monitors_linux()
        return _default_monitor()


# ----------------------------------------------------------------------------
# 屏幕采集
# ----------------------------------------------------------------------------


def _pil_available():
    try:
        import PIL  # noqa: F401
        from PIL import ImageGrab  # noqa: F401
        return True
    except Exception:
        return False


class _PillowCapture:
    """Pillow 采集：JPEG，速度快、体积小（macOS / Linux 优先使用）。"""

    name = "pillow-jpeg"

    def __init__(self):
        from PIL import ImageGrab, Image  # noqa: F401
        self._grab = ImageGrab.grab
        self._image = Image
        self._monitors = list_monitors()

    def monitors(self):
        return self._monitors

    def grab(self, monitor_index, scale):
        mons = self._monitors
        m = mons[max(0, min(int(monitor_index), len(mons) - 1))]
        im = self._grab(bbox=(m["x"], m["y"], m["x"] + m["w"], m["y"] + m["h"]))
        im = im.convert("RGB")
        w = max(32, int(round(m["w"] * scale)))
        h = max(32, int(round(m["h"] * scale)))
        if im.size != (w, h):
            im = im.resize((w, h), self._image.BILINEAR)
        raw = im.tobytes()
        return {"key": hashlib.md5(raw).digest(), "w": w, "h": h, "image": im}

    def encode(self, frame, quality=70):
        buf = io.BytesIO()
        frame["image"].save(buf, "JPEG", quality=int(quality))
        return buf.getvalue(), "image/jpeg"

    def close(self):
        pass


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]


def _session_locked():
    """当前会话是否处于锁屏状态（LogonUI.exe 在运行）——锁屏时 GDI 取不到安全桌面。"""
    if not IS_WIN:
        return False
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32FirstW.restype = wintypes.BOOL
        k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32NextW.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
        if not snap or snap == wintypes.HANDLE(-1).value:
            return False
        try:
            pe = _PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(pe)
            if not k32.Process32FirstW(snap, ctypes.byref(pe)):
                return False
            while True:
                if (pe.szExeFile or "").lower() == "logonui.exe":
                    return True
                if not k32.Process32NextW(snap, ctypes.byref(pe)):
                    break
        finally:
            k32.CloseHandle(snap)
    except Exception:
        pass
    return False


class _WinGdiCapture:
    """Windows GDI 采集（DIB section 直接读写）+ GDI+ JPEG 编码（失败回退 PNG），绘制鼠标指针。"""

    name = "gdi-jpeg"

    def __init__(self):
        _dpi_aware()
        self._hdc_screen = _gdi32.CreateDCW("DISPLAY", None, None, None)
        if not self._hdc_screen:
            self._hdc_screen = _user32.GetDC(None)
        if not self._hdc_screen:
            raise RuntimeError("无法获取屏幕设备上下文")
        self._hdc_mem = _gdi32.CreateCompatibleDC(self._hdc_screen)
        if not self._hdc_mem:
            raise RuntimeError("无法创建内存设备上下文")
        self._bmp = None
        self._bits = None
        self._bw = 0
        self._bh = 0
        self._monitors = _monitors_win()
        if not _gdiplus_init():
            self.name = "gdi-png"

    def monitors(self):
        return self._monitors

    def _ensure_bitmap(self, w, h):
        if self._bmp and self._bw == w and self._bh == h:
            return
        self._release_bitmap()
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB
        bits = ctypes.c_void_p()
        bmp = _gdi32.CreateDIBSection(self._hdc_screen, ctypes.byref(bmi), 0,
                                      ctypes.byref(bits), None, 0)
        if not bmp or not bits.value:
            raise RuntimeError("创建位图失败")
        self._bmp, self._bits = bmp, bits
        self._bw, self._bh = w, h

    def _release_bitmap(self):
        if self._bmp:
            _gdi32.DeleteObject(self._bmp)
            self._bmp = None
        self._bits = None
        self._bw = self._bh = 0

    def _draw_cursor(self, m, w, h, scale):
        try:
            ci = _CURSORINFO()
            ci.cbSize = ctypes.sizeof(_CURSORINFO)
            if not _user32.GetCursorInfo(ctypes.byref(ci)) or not ci.hCursor:
                return
            if not (ci.flags & 0x0001):  # CURSOR_SHOWING
                return
            px, py = ci.ptScreenPos.x, ci.ptScreenPos.y
            if not (m["x"] <= px < m["x"] + m["w"] and m["y"] <= py < m["y"] + m["h"]):
                return
            cx = int(round((px - m["x"]) * scale))
            cy = int(round((py - m["y"]) * scale))
            base = _user32.GetSystemMetrics(13)  # SM_CXCURSOR
            if base <= 0:
                base = 32
            size = max(12, min(96, int(round(base * scale))))
            _user32.DrawIconEx(self._hdc_mem, cx, cy, ci.hCursor, size, size, 0, None, 3)
        except Exception:
            pass

    def grab(self, monitor_index, scale):
        mons = self._monitors
        m = mons[max(0, min(int(monitor_index), len(mons) - 1))]
        w = max(32, min(4096, int(round(m["w"] * scale))))
        h = max(32, min(4096, int(round(m["h"] * scale))))
        self._ensure_bitmap(w, h)
        prev = _gdi32.SelectObject(self._hdc_mem, self._bmp)
        try:
            _gdi32.SetStretchBltMode(self._hdc_mem, 3)  # COLORONCOLOR
            ok = _gdi32.StretchBlt(self._hdc_mem, 0, 0, w, h,
                                   self._hdc_screen, m["x"], m["y"], m["w"], m["h"], 0x00CC0020)
            if not ok:
                err = ctypes.get_last_error()
                if _session_locked():
                    raise RuntimeError("服务器桌面已锁定，无法采集画面；请先在服务器上解锁（或登录）后再试")
                raise RuntimeError("StretchBlt 失败（错误码 %s）" % err)
            self._draw_cursor(m, w, h, scale)
        finally:
            _gdi32.SelectObject(self._hdc_mem, prev)
        raw = ctypes.string_at(self._bits, w * h * 4)
        # 直接用原始字节做“是否变化”的比较键：比每帧计算 md5 快得多（bytes 比较走 C 层 memcmp）
        return {"key": raw, "w": w, "h": h, "raw": raw}

    def encode(self, frame, quality=70):
        raw = frame.get("raw")
        if raw is None:
            raw = ctypes.string_at(self._bits, frame["w"] * frame["h"] * 4)
        if self.name == "gdi-jpeg":
            data = _gdiplus_jpeg(raw, frame["w"], frame["h"], quality)
            if data:
                return data, "image/jpeg"
            self.name = "gdi-png"
        rgb = bgra_to_rgb(raw, frame["w"], frame["h"])
        return png_encode_rgb(rgb, frame["w"], frame["h"]), "image/png"

    def close(self):
        try:
            self._release_bitmap()
        except Exception:
            pass
        try:
            if self._hdc_mem:
                _gdi32.DeleteDC(self._hdc_mem)
        except Exception:
            pass
        try:
            if self._hdc_screen:
                _user32.ReleaseDC(None, self._hdc_screen)
        except Exception:
            pass
        self._hdc_mem = None
        self._hdc_screen = None


if IS_WIN:
    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                    ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                    ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                    ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                    ("biClrImportant", wintypes.DWORD)]

    class _BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]

    class _POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    class _CURSORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                    ("hCursor", ctypes.c_void_p), ("ptScreenPos", _POINT)]

    _gdi32.CreateDCW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                 ctypes.c_void_p]
    _gdi32.CreateDCW.restype = ctypes.c_void_p
    _gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    _gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
    _gdi32.CreateCompatibleBitmap.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    _gdi32.CreateCompatibleBitmap.restype = ctypes.c_void_p
    _gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _gdi32.SelectObject.restype = ctypes.c_void_p
    _gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    _gdi32.DeleteObject.restype = wintypes.BOOL
    _gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
    _gdi32.DeleteDC.restype = wintypes.BOOL
    _gdi32.SetStretchBltMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _gdi32.SetStretchBltMode.restype = ctypes.c_int
    _gdi32.StretchBlt.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                  ctypes.c_int, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                  ctypes.c_int, ctypes.c_int, wintypes.DWORD]
    _gdi32.StretchBlt.restype = wintypes.BOOL
    _gdi32.GetDIBits.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT, wintypes.UINT,
                                 ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
    _gdi32.GetDIBits.restype = ctypes.c_int
    _user32.GetDC.argtypes = [ctypes.c_void_p]
    _user32.GetDC.restype = ctypes.c_void_p
    _user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _user32.ReleaseDC.restype = ctypes.c_int
    _user32.GetCursorInfo.argtypes = [ctypes.c_void_p]
    _user32.GetCursorInfo.restype = wintypes.BOOL
    _user32.DrawIconEx.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p,
                                   ctypes.c_int, ctypes.c_int, wintypes.UINT, ctypes.c_void_p,
                                   wintypes.UINT]
    _user32.DrawIconEx.restype = wintypes.BOOL
    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _user32.GetSystemMetrics.restype = ctypes.c_int
    _gdi32.CreateDIBSection.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT,
                                        ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
                                        wintypes.DWORD]
    _gdi32.CreateDIBSection.restype = ctypes.c_void_p

    # ---- GDI+ JPEG 编码（原生 C 实现，比纯 Python PNG 快一个数量级、体积小很多）----
    _gdiplus = None
    _gdiplus_ready = None
    _GP_TOKEN = None
    _GP_JPEG_CLSID = None
    _GP_QUALITY_GUID = None
    _ole32 = None
    _gpk32 = None

    class _GP_GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

    class _GP_STARTUP(ctypes.Structure):
        _fields_ = [("GdiplusVersion", ctypes.c_uint32),
                    ("DebugEventCallback", ctypes.c_void_p),
                    ("SuppressBackgroundThread", wintypes.BOOL),
                    ("SuppressExternalCodecs", wintypes.BOOL)]

    class _GP_ENCODER_PARAM(ctypes.Structure):
        _fields_ = [("Guid", _GP_GUID), ("NumberOfValues", ctypes.c_ulong),
                    ("Type", ctypes.c_ulong), ("Value", ctypes.c_void_p)]

    class _GP_ENCODER_PARAMS(ctypes.Structure):
        _fields_ = [("Count", ctypes.c_uint), ("Parameter", _GP_ENCODER_PARAM * 1)]

    def _gp_guid(text):
        import uuid as _uuid
        g = _GP_GUID()
        ctypes.memmove(ctypes.byref(g), _uuid.UUID(text).bytes_le, 16)
        return g

    def _gdiplus_init():
        global _gdiplus, _gdiplus_ready, _GP_TOKEN, _GP_JPEG_CLSID, _GP_QUALITY_GUID
        global _ole32, _gpk32
        if _gdiplus_ready is not None:
            return _gdiplus_ready
        _gdiplus_ready = False
        try:
            gp = ctypes.WinDLL("gdiplus", use_last_error=True)
            gp.GdiplusStartup.argtypes = [ctypes.POINTER(ctypes.c_size_t),
                                          ctypes.POINTER(_GP_STARTUP), ctypes.c_void_p]
            gp.GdiplusStartup.restype = ctypes.c_int
            gp.GdipCreateBitmapFromScan0.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                                     ctypes.c_int, ctypes.c_void_p,
                                                     ctypes.POINTER(ctypes.c_void_p)]
            gp.GdipCreateBitmapFromScan0.restype = ctypes.c_int
            gp.GdipSaveImageToFile.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR,
                                               ctypes.POINTER(_GP_GUID), ctypes.c_void_p]
            gp.GdipSaveImageToFile.restype = ctypes.c_int
            gp.GdipDisposeImage.argtypes = [ctypes.c_void_p]
            gp.GdipDisposeImage.restype = ctypes.c_int
            ole = None
            k32 = None
            tok = ctypes.c_size_t()
            si = _GP_STARTUP()
            si.GdiplusVersion = 1
            if gp.GdiplusStartup(ctypes.byref(tok), ctypes.byref(si), None) != 0:
                return False
            _GP_TOKEN = tok
            _GP_JPEG_CLSID = _gp_guid("557cf401-1a04-11d3-9a73-0000f81ef32e")
            _GP_QUALITY_GUID = _gp_guid("1d5be4b5-fa4a-452d-9cdd-5db35105e7eb")
            _gdiplus, _ole32, _gpk32 = gp, ole, k32
            _gdiplus_ready = True
        except Exception:
            _gdiplus_ready = False
        return _gdiplus_ready

    def _gp_temp_path():
        tid = threading.get_ident()
        return os.path.join(tempfile.gettempdir(), "sm_gp_%d_%d.jpg" % (os.getpid(), tid))

    def _gdiplus_jpeg(raw, w, h, quality=70):
        """把 32bpp BGRA（top-down）缓冲区编码为 JPEG；失败返回 None。"""
        if not _gdiplus_init():
            return None
        bmp = ctypes.c_void_p()
        if _gdiplus.GdipCreateBitmapFromScan0(int(w), int(h), int(w) * 4, 0x26200A,
                                              raw, ctypes.byref(bmp)) != 0:
            return None
        try:
            q = ctypes.c_ulong(int(max(10, min(100, int(quality)))))
            params = _GP_ENCODER_PARAMS()
            params.Count = 1
            params.Parameter[0].Guid = _GP_QUALITY_GUID
            params.Parameter[0].NumberOfValues = 1
            params.Parameter[0].Type = 4  # EncoderParameterValueTypeLong
            params.Parameter[0].Value = ctypes.cast(ctypes.byref(q), ctypes.c_void_p)
            path = _gp_temp_path()
            rc = _gdiplus.GdipSaveImageToFile(bmp, path, ctypes.byref(_GP_JPEG_CLSID),
                                              ctypes.cast(ctypes.byref(params), ctypes.c_void_p))
            if rc != 0:
                return None
            try:
                with open(path, "rb") as fh:
                    return fh.read()
            except OSError:
                return None
        except Exception:
            return None
        finally:
            _gdiplus.GdipDisposeImage(bmp)


class _UnixCmdCapture:
    """Unix 下的命令截图兜底（无 Pillow 时）。"""

    name = "cmd"

    def __init__(self):
        self.kind = None
        self._monitors = list_monitors()
        if IS_MAC and shutil.which("screencapture"):
            self.kind = "mac"
            self.name = "screencapture"
        elif IS_LINUX:
            if os.environ.get("WAYLAND_DISPLAY") and shutil.which("grim"):
                self.kind = "grim"
                self.name = "grim-jpeg"
            elif os.environ.get("DISPLAY") and shutil.which("import"):
                self.kind = "import"
                self.name = "import-jpeg"
            elif os.environ.get("DISPLAY") and shutil.which("scrot"):
                self.kind = "scrot"
                self.name = "scrot"
            elif os.environ.get("DISPLAY") and shutil.which("gnome-screenshot"):
                self.kind = "gnome"
                self.name = "gnome-screenshot"
        if not self.kind:
            raise RuntimeError("未找到可用的截图工具（可安装 Pillow、ImageMagick 或 scrot）")

    def monitors(self):
        return self._monitors

    def _mon(self, idx):
        mons = self._monitors
        return mons[max(0, min(int(idx), len(mons) - 1))]

    def grab(self, monitor_index, scale):
        m = self._mon(monitor_index)
        scale = max(MIN_SCALE, min(MAX_SCALE, float(scale)))
        data = None
        mime = "image/jpeg"
        if self.kind == "mac":
            fd, path = tempfile.mkstemp(prefix="sm_cap_", suffix=".jpg")
            os.close(fd)
            try:
                code, _, _ = _run(["screencapture", "-x", "-t", "jpg",
                                   "-R%d,%d,%d,%d" % (m["x"], m["y"], m["w"], m["h"]), path],
                                  timeout=5)
                if code == 0 and os.path.exists(path):
                    sips = shutil.which("sips")
                    if sips and scale < 0.98:
                        target = max(64, int(round(max(m["w"], m["h"]) * scale)))
                        _run([sips, "-Z", str(target), path], timeout=5)
                    with open(path, "rb") as fh:
                        data = fh.read()
            finally:
                try:
                    os.unlink(path)
                except OSError:
                    pass
        elif self.kind == "grim":
            args = ["grim", "-g", "%d,%d %dx%d" % (m["x"], m["y"], m["w"], m["h"]),
                    "-t", "jpeg", "-q", "70"]
            if scale < 0.98:
                args += ["-s", "%.2f" % scale]
            code, out, _ = _run(args + ["-"], timeout=5)
            if code == 0 and out:
                data = out
        elif self.kind == "import":
            pct = max(10, int(round(scale * 100)))
            args = ["import", "-window", "root",
                    "-crop", "%dx%d+%d+%d" % (m["w"], m["h"], m["x"], m["y"]), "+repage",
                    "-resize", "%d%%" % pct, "-quality", "70", "jpg:-"]
            code, out, _ = _run(args, timeout=5)
            if code == 0 and out:
                data = out
        else:
            fd, path = tempfile.mkstemp(prefix="sm_cap_", suffix=".jpg")
            os.close(fd)
            try:
                if self.kind == "scrot":
                    code, _, _ = _run(["scrot", "-o", "-q", "70",
                                       "-a", "%d,%d,%d,%d" % (m["x"], m["y"], m["w"], m["h"]),
                                       path], timeout=5)
                else:
                    code, _, _ = _run(["gnome-screenshot", "-f", path], timeout=5)
                if code == 0 and os.path.exists(path):
                    with open(path, "rb") as fh:
                        data = fh.read()
                    if path.endswith(".jpg") is False:
                        mime = "image/png"
            finally:
                try:
                    os.unlink(path)
                except OSError:
                    pass
        if not data:
            raise RuntimeError("截图命令 %s 执行失败" % self.name)
        w = max(32, int(round(m["w"] * scale)))
        h = max(32, int(round(m["h"] * scale)))
        return {"key": hashlib.md5(data).digest(), "w": w, "h": h,
                "data": data, "mime": mime}

    def encode(self, frame, quality=70):
        return frame["data"], frame["mime"]

    def close(self):
        pass


def prepare_capture():
    """创建屏幕采集器。Windows 始终使用原生 GDI（含鼠标指针绘制）。"""
    if IS_WIN:
        return _WinGdiCapture()
    if _pil_available():
        try:
            return _PillowCapture()
        except Exception:
            pass
    if has_graphical_session():
        return _UnixCmdCapture()
    raise RuntimeError("当前没有图形会话，无法采集屏幕")


# ----------------------------------------------------------------------------
# 鼠标 / 键盘注入
# ----------------------------------------------------------------------------

# --- Windows SendInput ---

_WIN_VK = {
    "Escape": 0x1B, "Tab": 0x09, "CapsLock": 0x14, "Enter": 0x0D, "Backspace": 0x08,
    "Space": 0x20, "Insert": 0x2D, "Delete": 0x2E, "Home": 0x24, "End": 0x23,
    "PageUp": 0x21, "PageDown": 0x22, "ArrowLeft": 0x25, "ArrowUp": 0x26,
    "ArrowRight": 0x27, "ArrowDown": 0x28, "PrintScreen": 0x2C, "ScrollLock": 0x91,
    "Pause": 0x13, "NumLock": 0x90, "ControlLeft": 0xA2, "ControlRight": 0xA3,
    "ShiftLeft": 0xA0, "ShiftRight": 0xA1, "AltLeft": 0xA4, "AltRight": 0xA5,
    "MetaLeft": 0x5B, "MetaRight": 0x5C, "Minus": 0xBD, "Equal": 0xBB,
    "BracketLeft": 0xDB, "BracketRight": 0xDD, "Backslash": 0xDC, "Semicolon": 0xBA,
    "Quote": 0xDE, "Backquote": 0xC0, "Comma": 0xBC, "Period": 0xBE, "Slash": 0xBF,
    "NumpadMultiply": 0x6A, "NumpadAdd": 0x6B, "NumpadSubtract": 0x6D,
    "NumpadDecimal": 0x6E, "NumpadDivide": 0x6F, "NumpadEnter": 0x0D,
    "Numpad0": 0x60, "Numpad1": 0x61, "Numpad2": 0x62, "Numpad3": 0x63,
    "Numpad4": 0x64, "Numpad5": 0x65, "Numpad6": 0x66, "Numpad7": 0x67,
    "Numpad8": 0x68, "Numpad9": 0x69, "IntlBackslash": 0xE2,
}
_WIN_KEYNAME_VK = {
    "Enter": 0x0D, "Escape": 0x1B, "Tab": 0x09, "Backspace": 0x08, "Delete": 0x2E,
    "Insert": 0x2D, "Home": 0x24, "End": 0x23, "PageUp": 0x21, "PageDown": 0x22,
    "ArrowLeft": 0x25, "ArrowUp": 0x26, "ArrowRight": 0x27, "ArrowDown": 0x28,
    "CapsLock": 0x14, " ": 0x20, "Shift": 0xA0, "Control": 0xA2, "Alt": 0xA4,
    "Meta": 0x5B, "PrintScreen": 0x2C, "ScrollLock": 0x91, "Pause": 0x13,
}
_WIN_EXT_VK = {0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x24, 0x23, 0x21, 0x22, 0xA3, 0xA5,
               0x90, 0x2C, 0x6F}


def win_key(code, key):
    """浏览器 KeyboardEvent.code / key → (vk, extended)。"""
    vk = _WIN_VK.get(code)
    if vk is None and code:
        if len(code) == 4 and code.startswith("Key"):
            vk = ord(code[3])
        elif len(code) == 6 and code.startswith("Digit"):
            vk = ord(code[5])
        elif re.fullmatch(r"F\d{1,2}", code):
            n = int(code[1:])
            if 1 <= n <= 24:
                vk = 0x70 + n - 1
    if vk is None and key:
        if key in _WIN_KEYNAME_VK:
            vk = _WIN_KEYNAME_VK[key]
        elif len(key) == 1:
            c = key.upper()
            if "A" <= c <= "Z" or "0" <= c <= "9":
                vk = ord(c)
    if not vk:
        return 0, False
    return vk, vk in _WIN_EXT_VK


if IS_WIN:
    _ULONG_PTR = ctypes.c_size_t

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                    ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", _ULONG_PTR)]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                    ("dwExtraInfo", _ULONG_PTR)]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
                    ("wParamH", wintypes.WORD)]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]

    class _INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]

    _user32.SendInput.argtypes = [wintypes.UINT, ctypes.c_void_p, ctypes.c_int]
    _user32.SendInput.restype = wintypes.UINT
    _user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
    _user32.MapVirtualKeyW.restype = wintypes.UINT

    _MF_MOVE = 0x0001
    _MF_LEFTDOWN, _MF_LEFTUP = 0x0002, 0x0004
    _MF_RIGHTDOWN, _MF_RIGHTUP = 0x0008, 0x0010
    _MF_MIDDLEDOWN, _MF_MIDDLEUP = 0x0020, 0x0040
    _MF_WHEEL, _MF_HWHEEL = 0x0800, 0x1000
    _MF_ABSOLUTE, _MF_VIRTUALDESK = 0x8000, 0x4000
    _KF_EXTENDED, _KF_KEYUP, _KF_UNICODE = 0x0001, 0x0002, 0x0004

    class _WinInput:
        name = "win32-sendinput"
        hint = ""

        def __init__(self):
            _dpi_aware()
            self._pressed = set()
            self._buttons = {0: False, 1: False, 2: False}

        def _send(self, inp):
            _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))

        def _mouse(self, flags, x=None, y=None, data=0):
            inp = _INPUT()
            inp.type = 0
            mi = inp.mi
            mi.mouseData = data & 0xFFFFFFFF
            mi.dwFlags = flags
            if x is not None:
                vx = _user32.GetSystemMetrics(76)
                vy = _user32.GetSystemMetrics(77)
                vw = max(2, _user32.GetSystemMetrics(78))
                vh = max(2, _user32.GetSystemMetrics(79))
                mi.dx = int(round((float(x) - vx) * 65535.0 / (vw - 1)))
                mi.dy = int(round((float(y) - vy) * 65535.0 / (vh - 1)))
            self._send(inp)

        def move(self, x, y):
            self._mouse(_MF_MOVE | _MF_ABSOLUTE | _MF_VIRTUALDESK, x, y)

        def button(self, btn, down):
            flags = {0: (_MF_LEFTDOWN, _MF_LEFTUP), 1: (_MF_MIDDLEDOWN, _MF_MIDDLEUP),
                     2: (_MF_RIGHTDOWN, _MF_RIGHTUP)}[btn]
            self._buttons[btn] = bool(down)
            self._mouse(flags[0] if down else flags[1])

        def wheel(self, dy, dx):
            if dy:
                self._mouse(_MF_WHEEL, data=int(dy) * 120)
            if dx:
                self._mouse(_MF_HWHEEL, data=int(dx) * 120)

        def _key_event(self, vk, down, extended=False):
            inp = _INPUT()
            inp.type = 1
            ki = inp.ki
            ki.wVk = vk
            ki.wScan = _user32.MapVirtualKeyW(vk, 0) & 0xFFFF
            flags = 0
            if extended:
                flags |= _KF_EXTENDED
            if not down:
                flags |= _KF_KEYUP
            ki.dwFlags = flags
            self._send(inp)

        def key(self, code, key, down):
            vk, ext = win_key(code, key)
            if not vk:
                return
            self._key_event(vk, down, ext)
            if down:
                self._pressed.add((vk, ext))
            else:
                self._pressed.discard((vk, ext))

        def text(self, s):
            data = s.encode("utf-16-le")
            for i in range(0, len(data), 2):
                unit = data[i] | (data[i + 1] << 8)
                if unit == 0:
                    continue
                for flags in (_KF_UNICODE, _KF_UNICODE | _KF_KEYUP):
                    inp = _INPUT()
                    inp.type = 1
                    ki = inp.ki
                    ki.wVk = 0
                    ki.wScan = unit
                    ki.dwFlags = flags
                    self._send(inp)

        def release_all(self):
            for btn, down in list(self._buttons.items()):
                if down:
                    try:
                        self.button(btn, False)
                    except Exception:
                        pass
            for vk, ext in list(self._pressed):
                try:
                    self._key_event(vk, False, ext)
                except Exception:
                    pass
            self._pressed.clear()


# --- Linux xdotool ---

_XDOTOOL_KEYSYM = {
    "Escape": "Escape", "Tab": "Tab", "CapsLock": "Caps_Lock", "Enter": "Return",
    "Backspace": "BackSpace", "Space": "space", "Insert": "Insert", "Delete": "Delete",
    "Home": "Home", "End": "End", "PageUp": "Prior", "PageDown": "Next",
    "ArrowLeft": "Left", "ArrowUp": "Up", "ArrowRight": "Right", "ArrowDown": "Down",
    "PrintScreen": "Print", "ScrollLock": "Scroll_Lock", "Pause": "Pause",
    "NumLock": "Num_Lock", "ControlLeft": "Control_L", "ControlRight": "Control_R",
    "ShiftLeft": "Shift_L", "ShiftRight": "Shift_R", "AltLeft": "Alt_L",
    "AltRight": "Alt_R", "MetaLeft": "Super_L", "MetaRight": "Super_R",
    "Minus": "minus", "Equal": "equal", "BracketLeft": "bracketleft",
    "BracketRight": "bracketright", "Backslash": "backslash", "Semicolon": "semicolon",
    "Quote": "apostrophe", "Backquote": "grave", "Comma": "comma", "Period": "period",
    "Slash": "slash", "NumpadMultiply": "KP_Multiply", "NumpadAdd": "KP_Add",
    "NumpadSubtract": "KP_Subtract", "NumpadDecimal": "KP_Decimal",
    "NumpadDivide": "KP_Divide", "NumpadEnter": "KP_Enter",
    "Numpad0": "KP_0", "Numpad1": "KP_1", "Numpad2": "KP_2", "Numpad3": "KP_3",
    "Numpad4": "KP_4", "Numpad5": "KP_5", "Numpad6": "KP_6", "Numpad7": "KP_7",
    "Numpad8": "KP_8", "Numpad9": "KP_9",
}


def xdotool_keysym(code, key):
    ks = _XDOTOOL_KEYSYM.get(code)
    if ks:
        return ks
    if code:
        if len(code) == 4 and code.startswith("Key"):
            return code[3].lower()
        if len(code) == 6 and code.startswith("Digit"):
            return code[5]
        if re.fullmatch(r"F\d{1,2}", code):
            return code
    if key:
        if key == " ":
            return "space"
        if len(key) == 1:
            return key.lower() if key.isalpha() else key
        if key in ("Enter", "Escape", "Tab", "Backspace", "Delete", "Insert", "Home", "End"):
            return _XDOTOOL_KEYSYM.get(key, key)
    return ""


class _XdotoolInput:
    name = "xdotool"
    hint = "提示：Wayland 桌面下 xdotool 可能无法注入事件"

    def __init__(self):
        if not os.environ.get("DISPLAY"):
            raise RuntimeError("没有 DISPLAY（当前不是 X11 会话）")
        self.bin = shutil.which("xdotool")
        if not self.bin:
            raise RuntimeError("未安装 xdotool（例如：sudo apt install xdotool）")
        self._pressed = set()
        self._buttons = {0: False, 1: False, 2: False}

    def _run(self, *args):
        try:
            subprocess.run([self.bin] + [str(a) for a in args], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=3, check=False)
        except Exception:
            pass

    def move(self, x, y):
        self._run("mousemove", int(round(x)), int(round(y)))

    def button(self, btn, down):
        self._buttons[btn] = bool(down)
        self._run("mousedown" if down else "mouseup", btn + 1)

    def wheel(self, dy, dx):
        repeat = min(10, max(1, abs(int(dy))))
        if dy:
            self._run("click", "--repeat", repeat, "--delay", "15", 4 if dy > 0 else 5)
        if dx:
            repeat = min(10, max(1, abs(int(dx))))
            self._run("click", "--repeat", repeat, "--delay", "15", 7 if dx > 0 else 6)

    def key(self, code, key, down):
        ks = xdotool_keysym(code, key)
        if not ks:
            return
        self._run("keydown" if down else "keyup", ks)
        if down:
            self._pressed.add(ks)
        else:
            self._pressed.discard(ks)

    def text(self, s):
        self._run("type", "--delay", "0", "--", s)

    def release_all(self):
        for btn, down in list(self._buttons.items()):
            if down:
                self._run("mouseup", btn + 1)
        for ks in list(self._pressed):
            self._run("keyup", ks)
        self._pressed.clear()
        self._buttons = {0: False, 1: False, 2: False}


# --- macOS Quartz ---

_MAC_KEYCODE = {
    "KeyA": 0, "KeyS": 1, "KeyD": 2, "KeyF": 3, "KeyH": 4, "KeyG": 5, "KeyZ": 6,
    "KeyX": 7, "KeyC": 8, "KeyV": 9, "KeyB": 11, "KeyQ": 12, "KeyW": 13, "KeyE": 14,
    "KeyR": 15, "KeyY": 16, "KeyT": 17, "Digit1": 18, "Digit2": 19, "Digit3": 20,
    "Digit4": 21, "Digit6": 22, "Digit5": 23, "Equal": 24, "Digit9": 25, "Digit7": 26,
    "Minus": 27, "Digit8": 28, "Digit0": 29, "BracketRight": 30, "KeyO": 31, "KeyU": 32,
    "BracketLeft": 33, "KeyI": 34, "KeyP": 35, "Enter": 36, "KeyL": 37, "KeyJ": 38,
    "Quote": 39, "KeyK": 40, "Semicolon": 41, "Backslash": 42, "Comma": 43, "Slash": 44,
    "KeyN": 45, "KeyM": 46, "Period": 47, "Tab": 48, "Space": 49, "Backquote": 50,
    "Backspace": 51, "Escape": 53, "MetaRight": 54, "MetaLeft": 55, "ShiftLeft": 56,
    "CapsLock": 57, "AltLeft": 58, "ControlLeft": 59, "ShiftRight": 60, "AltRight": 61,
    "ControlRight": 62, "F1": 122, "F2": 120, "F3": 99, "F4": 118, "F5": 96, "F6": 97,
    "F7": 98, "F8": 100, "F9": 101, "F10": 109, "F11": 103, "F12": 111, "Home": 115,
    "PageUp": 116, "Delete": 117, "End": 119, "PageDown": 121, "ArrowLeft": 123,
    "ArrowRight": 124, "ArrowDown": 125, "ArrowUp": 126, "Numpad0": 82, "Numpad1": 83,
    "Numpad2": 84, "Numpad3": 85, "Numpad4": 86, "Numpad5": 87, "Numpad6": 88,
    "Numpad7": 89, "Numpad8": 91, "Numpad9": 92, "NumpadMultiply": 67, "NumpadAdd": 69,
    "NumpadSubtract": 78, "NumpadDivide": 75, "NumpadDecimal": 65, "NumpadEnter": 76,
}


if IS_MAC:
    class _CGPoint(ctypes.Structure):
        _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

    class _MacInput:
        name = "quartz-cgevent"
        hint = ""

        def __init__(self):
            cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
            self.cg = cg
            cg.CGEventSourceCreate.argtypes = [ctypes.c_int32]
            cg.CGEventSourceCreate.restype = ctypes.c_void_p
            cg.CGEventCreateMouseEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, _CGPoint,
                                                   ctypes.c_uint32]
            cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
            cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16,
                                                      ctypes.c_bool]
            cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
            cg.CGEventKeyboardSetUnicodeString.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                                            ctypes.POINTER(ctypes.c_uint16)]
            cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
            cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
            cg.CGEventCreateScrollWheelEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32,
                                                          ctypes.c_uint32, ctypes.c_int32]
            cg.CGEventCreateScrollWheelEvent.restype = ctypes.c_void_p
            cg.CGEventSetLocation.argtypes = [ctypes.c_void_p, _CGPoint]
            cf.CFRelease.argtypes = [ctypes.c_void_p]
            self.src = cg.CGEventSourceCreate(1)  # HIDSystemState
            self.x = 0.0
            self.y = 0.0
            self._flags = 0
            self._buttons = {0: False, 1: False, 2: False}
            self._pressed = set()
            try:
                cg.CGPreflightPostEventAccess.restype = ctypes.c_bool
                if not cg.CGPreflightPostEventAccess():
                    self.hint = ("需要在「系统设置 → 隐私与安全性 → 辅助功能」中授权运行面板的程序"
                                 "（终端 / Python）才能控制鼠标键盘")
            except Exception:
                pass

        def _post(self, ev):
            if ev:
                self.cg.CGEventPost(0, ev)  # kCGHIDEventTap
                ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation").CFRelease(ev)

        def _mouse(self, mtype, button=0):
            ev = self.cg.CGEventCreateMouseEvent(self.src, mtype, _CGPoint(self.x, self.y), button)
            self._post(ev)

        def move(self, x, y):
            self.x, self.y = float(x), float(y)
            self._mouse(5)  # kCGEventMouseMoved

        def button(self, btn, down):
            self._buttons[btn] = bool(down)
            if btn == 0:
                mtype, mb = (1, 0) if down else (2, 0)
            elif btn == 2:
                mtype, mb = (3, 1) if down else (4, 1)
            else:
                mtype, mb = (25, 2) if down else (26, 2)
            self._mouse(mtype, mb)

        def wheel(self, dy, dx):
            if dy:
                ev = self.cg.CGEventCreateScrollWheelEvent(self.src, 0, 1, int(dy))
                if ev:
                    self.cg.CGEventSetLocation(ev, _CGPoint(self.x, self.y))
                    self._post(ev)
            if dx:
                ev = self.cg.CGEventCreateScrollWheelEvent(self.src, 0, 2, 0, int(dx))
                if ev:
                    self.cg.CGEventSetLocation(ev, _CGPoint(self.x, self.y))
                    self._post(ev)

        def key(self, code, key, down):
            kc = _MAC_KEYCODE.get(code)
            mods = {"ShiftLeft": 0x20000, "ShiftRight": 0x20000, "ControlLeft": 0x40000,
                    "ControlRight": 0x40000, "AltLeft": 0x80000, "AltRight": 0x80000,
                    "MetaLeft": 0x100000, "MetaRight": 0x100000}
            if code in mods:
                if down:
                    self._flags |= mods[code]
                else:
                    self._flags &= ~mods[code]
            if kc is None:
                return
            ev = self.cg.CGEventCreateKeyboardEvent(self.src, kc, bool(down))
            if ev:
                self.cg.CGEventSetFlags(ev, self._flags)
                self._post(ev)
            if down:
                self._pressed.add(kc)
            else:
                self._pressed.discard(kc)

        def text(self, s):
            data = s.encode("utf-16-le")
            n = len(data) // 2
            if not n:
                return
            units = (ctypes.c_uint16 * n).from_buffer_copy(data)
            for down in (True, False):
                ev = self.cg.CGEventCreateKeyboardEvent(self.src, 0, down)
                if not ev:
                    continue
                self.cg.CGEventKeyboardSetUnicodeString(ev, n, units)
                self.cg.CGEventSetFlags(ev, self._flags)
                self._post(ev)

        def release_all(self):
            for btn, down in list(self._buttons.items()):
                if down:
                    try:
                        self.button(btn, False)
                    except Exception:
                        pass
            for kc in list(self._pressed):
                try:
                    ev = self.cg.CGEventCreateKeyboardEvent(self.src, kc, False)
                    self._post(ev)
                except Exception:
                    pass
            self._pressed.clear()


def make_input():
    if IS_WIN:
        return _WinInput()
    if IS_MAC:
        return _MacInput()
    if IS_LINUX:
        return _XdotoolInput()
    raise RuntimeError("不支持的系统：%s" % platform.system())


# ----------------------------------------------------------------------------
# 能力探测
# ----------------------------------------------------------------------------

_INFO_CACHE = None
_INFO_LOCK = threading.Lock()


def detect_capabilities():
    """返回 {view, control, capture, input, hint, monitors}。"""
    res = {"view": False, "control": False, "capture": None, "input": None,
           "hint": "", "monitors": []}
    hints = []
    try:
        cap = prepare_capture()
        try:
            res["monitors"] = cap.monitors()
            res["view"] = True
            res["capture"] = cap.name
        finally:
            try:
                cap.close()
            except Exception:
                pass
    except Exception as exc:
        hints.append("屏幕采集不可用：%s" % exc)
    try:
        inp = make_input()
        res["control"] = True
        res["input"] = inp.name
        if getattr(inp, "hint", ""):
            hints.append(inp.hint)
    except Exception as exc:
        hints.append("鼠标键盘控制不可用：%s" % exc)
    res["hint"] = "；".join([h for h in hints if h])
    if res["view"] and not res["monitors"]:
        res["monitors"] = _default_monitor()
    return res


def info(refresh=False):
    """HTTP /api/remote 使用：带缓存的探测结果。"""
    if _is_session0():
        return _agent_info(refresh)
    global _INFO_CACHE
    with _INFO_LOCK:
        if _INFO_CACHE is None or refresh:
            _INFO_CACHE = detect_capabilities()
        data = dict(_INFO_CACHE)
    data["ok"] = True
    data["platform"] = "windows" if IS_WIN else ("macos" if IS_MAC else "linux")
    data["defaults"] = {"scale": DEFAULT_SCALE, "fps": DEFAULT_FPS}
    return data


# ----------------------------------------------------------------------------
# WebSocket 会话
# ----------------------------------------------------------------------------


def _wheel_ticks(value):
    """浏览器滚轮增量（像素）→ 滚轮格数（正数=向上/远离用户）。"""
    if not value:
        return 0
    steps = int(round(abs(value) / 100.0))
    if steps < 1:
        steps = 1
    return -steps if value > 0 else steps


class _RemoteSession:
    def __init__(self, ws):
        self.ws = ws
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.stop = threading.Event()
        self.ack = 0
        self.max_inflight = 3  # 允许 3 帧在途：吸收 Wi-Fi 抖动/偶发高延迟的 ACK
        self.paused = False
        self.monitor = 0
        self.scale = DEFAULT_SCALE
        self.fps = DEFAULT_FPS
        self.quality = 70
        self.seq = 0
        self.input = None
        self.control = False
        self.monitors = []
        self.hint = ""
        self.dirty = True

    # ---- 向浏览器发送 ----
    def _send_json(self, obj):
        try:
            self.ws.send_text(json.dumps(obj, ensure_ascii=False))
        except Exception:
            pass

    def run(self):
        cap = None
        error = None
        try:
            cap = prepare_capture()
        except Exception as exc:
            error = str(exc)
        try:
            self.input = make_input()
            self.control = True
            self.hint = getattr(self.input, "hint", "") or ""
        except Exception as exc:
            self.control = False
            msg = "鼠标键盘控制不可用：%s" % exc
            self.hint = (self.hint + "；" + msg) if self.hint else msg
        if cap is None:
            self._send_json({"type": "info", "view": False, "control": False,
                             "error": error or "无法采集屏幕", "capture": None,
                             "input": None, "monitors": [], "hint": self.hint})
            return
        self.monitors = cap.monitors()
        for i, m in enumerate(self.monitors):
            if m.get("primary"):
                self.monitor = i
                break
        self._send_json({
            "type": "info", "view": True, "control": self.control,
            "capture": cap.name, "input": self.input.name if self.input else None,
            "monitors": self.monitors, "hint": self.hint,
            "scale": self.scale, "fps": self.fps, "quality": self.quality,
        })
        rt = threading.Thread(target=self._reader, name="remote-reader", daemon=True)
        rt.start()
        try:
            self._capture_loop(cap)
        finally:
            self.stop.set()
            with self.cond:
                self.cond.notify_all()
            if self.input is not None:
                try:
                    self.input.release_all()
                except Exception:
                    pass
            try:
                cap.close()
            except Exception:
                pass

    def _capture_loop(self, cap):
        last_key = None
        while not self.stop.is_set():
            if self.paused:
                last_key = None
                self.stop.wait(0.12)
                continue
            t0 = time.time()
            with self.cond:
                mon, scale, fps, quality = self.monitor, self.scale, self.fps, self.quality
                dirty = self.dirty
                self.dirty = False
            try:
                frame = cap.grab(mon, scale)
            except Exception as exc:
                self._send_json({"type": "error", "fatal": True,
                                 "error": "屏幕采集失败：%s" % exc})
                return
            if frame["key"] != last_key or dirty:
                # 允许最多 2 帧在途：先等上一帧被确认再发送，既隐藏一次 RTT，又避免慢客户端堆积
                # （TCP 有序，浏览器只保留最新帧；若等待期间 ACK 仍没到，则本轮丢弃该帧）
                waited = False
                if self.seq - self.ack >= self.max_inflight:
                    waited = True
                    deadline = time.time() + 0.22
                    with self.cond:
                        while self.seq - self.ack >= self.max_inflight and not self.stop.is_set():
                            remain = deadline - time.time()
                            if remain <= 0:
                                break
                            self.cond.wait(remain)
                if not (waited and self.seq - self.ack >= self.max_inflight):
                    try:
                        t1 = time.time()
                        data, mime = cap.encode(frame, quality)
                        encode_ms = (time.time() - t1) * 1000.0
                    except Exception as exc:
                        self._send_json({"type": "error", "fatal": True,
                                         "error": "画面编码失败：%s" % exc})
                        return
                    last_key = frame["key"]
                    self.seq += 1
                    seq = self.seq
                    meta = {"type": "frame", "seq": seq, "w": frame["w"], "h": frame["h"],
                            "mime": mime, "bytes": len(data),
                            "ms": round((time.time() - t0) * 1000.0, 1),
                            "enc_ms": round(encode_ms, 1)}
                    try:
                        self.ws.send_text(json.dumps(meta))
                        self.ws.send_bin(data)
                    except Exception:
                        return
            interval = 1.0 / max(1, fps)
            spent = time.time() - t0
            if spent < interval:
                self.stop.wait(interval - spent)

    # ---- 接收浏览器事件 ----
    def _reader(self):
        try:
            while not self.stop.is_set():
                op, payload = self.ws.read_frame()
                if op is None or op == 0x8:
                    break
                if op == 0x9:
                    try:
                        self.ws._send_frame(0xA, payload)
                    except Exception:
                        break
                    continue
                if op != 0x1:
                    continue
                try:
                    msg = json.loads(payload.decode("utf-8"))
                except Exception:
                    continue
                if isinstance(msg, dict):
                    self._handle(msg)
        except Exception:
            pass
        finally:
            self.stop.set()
            with self.cond:
                self.cond.notify_all()

    def _handle(self, msg):
        mtype = msg.get("type")
        if mtype == "ack":
            try:
                seq = int(msg.get("seq") or 0)
            except (TypeError, ValueError):
                seq = 0
            with self.cond:
                if seq > self.ack:
                    self.ack = seq
                self.cond.notify_all()
        elif mtype == "pause":
            self.paused = bool(msg.get("paused"))
            if not self.paused:
                self.dirty = True
        elif mtype == "ping":
            self._send_json({"type": "pong", "t": msg.get("t")})
        elif mtype == "config":
            with self.cond:
                if "scale" in msg:
                    self.scale = _clamp(msg.get("scale"), MIN_SCALE, MAX_SCALE, self.scale)
                if "fps" in msg:
                    self.fps = int(_clamp(msg.get("fps"), 1, MAX_FPS, self.fps))
                if "quality" in msg:
                    self.quality = int(_clamp(msg.get("quality"), 30, 95, self.quality))
                if "monitor" in msg and self.monitors:
                    try:
                        mi = int(msg.get("monitor"))
                    except (TypeError, ValueError):
                        mi = self.monitor
                    self.monitor = max(0, min(len(self.monitors) - 1, mi))
                state = {"monitor": self.monitor, "scale": self.scale, "fps": self.fps,
                         "quality": self.quality}
                self.dirty = True
            self._send_json(dict(state, type="config_ok"))
        elif mtype == "mouse":
            self._handle_mouse(msg)
        elif mtype == "key":
            self._handle_key(msg)
        elif mtype == "text":
            text = str(msg.get("text") or "")[:2048]
            if text and self.input is not None:
                try:
                    self.input.text(text)
                except Exception:
                    pass

    def _monitor_info(self):
        if not self.monitors:
            return None
        return self.monitors[max(0, min(self.monitor, len(self.monitors) - 1))]

    def _handle_mouse(self, msg):
        if self.input is None:
            return
        m = self._monitor_info()
        if not m:
            return
        try:
            nx = max(0.0, min(1.0, float(msg.get("nx", 0))))
            ny = max(0.0, min(1.0, float(msg.get("ny", 0))))
        except (TypeError, ValueError):
            return
        x = m["x"] + nx * m["w"]
        y = m["y"] + ny * m["h"]
        action = msg.get("action")
        try:
            if action == "move":
                self.input.move(x, y)
            elif action == "down":
                try:
                    btn = int(msg.get("button", 0))
                except (TypeError, ValueError):
                    btn = 0
                if btn not in (0, 1, 2):
                    btn = 0
                self.input.move(x, y)
                self.input.button(btn, True)
            elif action == "up":
                # 抬起按键不再移动光标，否则用中心点释放会导致光标跳动
                try:
                    btn = int(msg.get("button", 0))
                except (TypeError, ValueError):
                    btn = 0
                if btn not in (0, 1, 2):
                    btn = 0
                self.input.button(btn, False)
            elif action == "wheel":
                dy = _wheel_ticks(float(msg.get("dy") or 0))
                dx = -_wheel_ticks(float(msg.get("dx") or 0))
                if dy or dx:
                    self.input.wheel(dy, dx)
        except Exception:
            pass

    def _handle_key(self, msg):
        if self.input is None:
            return
        code = str(msg.get("code") or "")[:40]
        key = str(msg.get("key") or "")[:40]
        try:
            self.input.key(code, key, msg.get("action") == "down")
        except Exception:
            pass


# ----------------------------------------------------------------------------
# 交互式桌面代理（Windows 服务 / 会话 0 场景）
# ----------------------------------------------------------------------------
# 当本服务运行在会话 0（计划任务 / 服务，如 LocalSystem）时，GDI 截屏与 SendInput
# 都只能作用于会话 0 的空桌面，因此改为：由本进程（拥有 SYSTEM 权限）把
# remote_desktop.py --agent 启动到当前活动的交互式桌面会话（控制台或 RDP 登录
# 的会话），再由本进程把浏览器的 /api/remote 与 /ws/remote 请求转给它。
AGENT_PORT = 18900
AGENT_IDLE = 1800.0
AGENT_BUILD = str(int(os.path.getmtime(os.path.abspath(__file__))))
_AGENT_LOCK = threading.Lock()
_AGENT_LAST_ACTIVE = [time.time()]
_AGENT_INFO_CACHE = {"pid": None, "data": None, "t": 0.0}


def _my_session_id():
    if not IS_WIN:
        return -1
    try:
        sid = wintypes.DWORD()
        if _k32.ProcessIdToSessionId(_k32.GetCurrentProcessId(), ctypes.byref(sid)):
            return int(sid.value)
    except Exception:
        pass
    return -1


def _is_session0():
    return IS_WIN and _my_session_id() == 0


def _agent_ping(port, timeout=1.0):
    try:
        conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
        try:
            conn.request("GET", "/ping")
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status != 200:
                return None
            data = json.loads(raw.decode("utf-8"))
            if isinstance(data, dict):
                data["ok"] = bool(data.get("ok"))
                return data
        finally:
            conn.close()
    except Exception:
        pass
    return None


def _agent_http(port, path, timeout=8.0):
    conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        raw = resp.read()
        if resp.status != 200:
            raise RuntimeError("HTTP %d" % resp.status)
        return json.loads(raw.decode("utf-8"))
    finally:
        conn.close()


def ensure_agent(port=None):
    """确保交互式会话中运行着代理；返回 ping 信息（含 ok / error）。"""
    global _AGENT_INFO_CACHE
    port = int(port or AGENT_PORT)
    with _AGENT_LOCK:
        p = _agent_ping(port, 0.8)
        if p and p.get("ok"):
            if p.get("build") == AGENT_BUILD:
                return p
            # 代理与当前代码版本不一致：通知旧代理退出，然后重新拉起
            try:
                _agent_http(port, "/quit", 1.5)
            except Exception:
                pass
            time.sleep(0.3)
        if not IS_WIN:
            return {"ok": False, "error": "当前平台不支持桌面代理"}
        try:
            ok, err = _spawn_agent(port)
        except Exception as exc:
            ok, err = False, "启动远程控制代理失败：%s" % exc
        if not ok:
            _AGENT_INFO_CACHE = {"pid": None, "data": None, "t": 0.0}
            return {"ok": False, "error": err}
        deadline = time.time() + 8.0
        while time.time() < deadline:
            p = _agent_ping(port, 0.8)
            if p and p.get("ok") and p.get("build") == AGENT_BUILD:
                _AGENT_INFO_CACHE = {"pid": p.get("pid"), "data": None, "t": 0.0}
                return p
            time.sleep(0.2)
        return {"ok": False, "error": "远程控制代理启动超时（请检查交互式桌面会话是否正常）"}


def _agent_unavailable(hint):
    return {"ok": True, "view": False, "control": False, "capture": None, "input": None,
            "hint": hint, "monitors": [], "mode": "agent",
            "defaults": {"scale": DEFAULT_SCALE, "fps": DEFAULT_FPS}}


def _agent_info(refresh=False):
    global _AGENT_INFO_CACHE
    p = ensure_agent()
    if not p.get("ok"):
        return _agent_unavailable(p.get("error") or "远程控制代理不可用")
    cache = _AGENT_INFO_CACHE
    now = time.time()
    if (not refresh and cache.get("data") is not None and cache.get("pid") == p.get("pid")
            and now - cache.get("t", 0.0) < 30.0):
        data = dict(cache["data"])
    else:
        try:
            data = _agent_http(AGENT_PORT, "/api/remote" + ("?refresh=1" if refresh else ""), 15.0)
        except Exception as exc:
            return _agent_unavailable("远程控制代理无响应：%s" % exc)
        _AGENT_INFO_CACHE = {"pid": p.get("pid"), "data": data, "t": time.time()}
    data = dict(data)
    data["mode"] = "agent"
    data["agent"] = {"session": p.get("session"), "user": p.get("user", ""), "pid": p.get("pid")}
    return data


if IS_WIN:
    # Windows 默认定时器精度 15.6ms，会让 Event.wait(0.03) 实际睡 ~47ms；提高到 1ms
    try:
        ctypes.WinDLL("winmm").timeBeginPeriod(1)
    except Exception:
        pass
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _wts = ctypes.WinDLL("wtsapi32", use_last_error=True)
    _adv = ctypes.WinDLL("advapi32", use_last_error=True)
    _uenv = ctypes.WinDLL("userenv", use_last_error=True)

    class _WTS_SESSION_INFOW(ctypes.Structure):
        _fields_ = [("SessionId", wintypes.DWORD),
                    ("pWinStationName", wintypes.LPWSTR),
                    ("State", ctypes.c_int)]

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.c_void_p), ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE),
        ]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                    ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]

    class _LUID(ctypes.Structure):
        _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]

    class _LUID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Luid", _LUID), ("Attributes", wintypes.DWORD)]

    class _TOKEN_PRIVILEGES(ctypes.Structure):
        _fields_ = [("PrivilegeCount", wintypes.DWORD), ("Privileges", _LUID_AND_ATTRIBUTES * 1)]

    _k32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    _k32.ProcessIdToSessionId.restype = wintypes.BOOL
    _k32.GetCurrentProcess.restype = wintypes.HANDLE
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL

    _wts.WTSEnumerateSessionsW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(_WTS_SESSION_INFOW)), ctypes.POINTER(wintypes.DWORD)]
    _wts.WTSEnumerateSessionsW.restype = wintypes.BOOL
    _wts.WTSFreeMemory.argtypes = [ctypes.c_void_p]
    _wts.WTSFreeMemory.restype = None
    _wts.WTSQueryUserToken.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    _wts.WTSQueryUserToken.restype = wintypes.BOOL
    _wts.WTSQuerySessionInformationW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_int,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD)]
    _wts.WTSQuerySessionInformationW.restype = wintypes.BOOL

    _adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    _adv.OpenProcessToken.restype = wintypes.BOOL
    _adv.LookupPrivilegeValueW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.POINTER(_LUID)]
    _adv.LookupPrivilegeValueW.restype = wintypes.BOOL
    _adv.AdjustTokenPrivileges.argtypes = [
        wintypes.HANDLE, wintypes.BOOL, ctypes.POINTER(_TOKEN_PRIVILEGES),
        wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p]
    _adv.AdjustTokenPrivileges.restype = wintypes.BOOL
    _adv.CreateProcessAsUserW.argtypes = [
        wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPWSTR,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD,
        ctypes.c_void_p, wintypes.LPCWSTR,
        ctypes.POINTER(_STARTUPINFOW), ctypes.POINTER(_PROCESS_INFORMATION)]
    _adv.CreateProcessAsUserW.restype = wintypes.BOOL
    _uenv.CreateEnvironmentBlock.argtypes = [ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.BOOL]
    _uenv.CreateEnvironmentBlock.restype = wintypes.BOOL
    _uenv.DestroyEnvironmentBlock.argtypes = [ctypes.c_void_p]
    _uenv.DestroyEnvironmentBlock.restype = wintypes.BOOL

    def _enable_privilege(name):
        token_adjust, token_query, enabled = 0x20, 0x8, 0x2
        h = wintypes.HANDLE()
        if not _adv.OpenProcessToken(_k32.GetCurrentProcess(), token_adjust | token_query, ctypes.byref(h)):
            return False
        try:
            luid = _LUID()
            if not _adv.LookupPrivilegeValueW(None, name, ctypes.byref(luid)):
                return False
            tp = _TOKEN_PRIVILEGES()
            tp.PrivilegeCount = 1
            tp.Privileges[0].Luid = luid
            tp.Privileges[0].Attributes = enabled
            ok = bool(_adv.AdjustTokenPrivileges(h, False, ctypes.byref(tp), 0, None, None))
            return ok and ctypes.get_last_error() == 0
        finally:
            _k32.CloseHandle(h)

    def _session_user(session_id):
        buf = ctypes.c_void_p()
        n = wintypes.DWORD()
        # WTSUserName = 5
        if _wts.WTSQuerySessionInformationW(None, session_id, 5, ctypes.byref(buf), ctypes.byref(n)) and buf.value:
            try:
                return ctypes.wstring_at(buf.value) or ""
            finally:
                _wts.WTSFreeMemory(buf)
        return ""

    def _active_desktop_sessions():
        """返回活动（WTSActive）且非 0 的会话号列表。"""
        pp = ctypes.POINTER(_WTS_SESSION_INFOW)()
        count = wintypes.DWORD()
        if not _wts.WTSEnumerateSessionsW(None, 0, 1, ctypes.byref(pp), ctypes.byref(count)):
            raise OSError(ctypes.get_last_error(), "WTSEnumerateSessionsW 失败")
        found = []
        try:
            for i in range(count.value):
                s = pp[i]
                if s.SessionId != 0 and s.State == 0:  # WTSActive
                    found.append(int(s.SessionId))
        finally:
            _wts.WTSFreeMemory(ctypes.cast(pp, ctypes.c_void_p))
        return found

    def _spawn_agent(port):
        """在活动交互式会话中启动代理；返回 (ok, 错误说明)。"""
        for priv in ("SeTcbPrivilege", "SeAssignPrimaryTokenPrivilege", "SeIncreaseQuotaPrivilege"):
            _enable_privilege(priv)
        try:
            active = _active_desktop_sessions()
        except OSError as exc:
            return False, "枚举桌面会话失败（错误 %s）" % exc
        if not active:
            return False, "未检测到已登录的交互式桌面会话，请先在本机（或远程桌面）登录 Windows 桌面后再试"
        last_err = ""
        for sid in sorted(set(active)):
            token = wintypes.HANDLE()
            if not _wts.WTSQueryUserToken(sid, ctypes.byref(token)):
                last_err = "会话 %d 获取用户令牌失败（错误 %d）" % (sid, ctypes.get_last_error())
                continue
            try:
                ok, err = _launch_as_token(token, sid, port, _session_user(sid))
                if ok:
                    return True, ""
                last_err = err
            finally:
                _k32.CloseHandle(token)
        return False, last_err or "无法在交互式桌面会话中启动远程控制代理"

    def _launch_as_token(token, sid, port, user):
        py = sys.executable
        pyw = os.path.join(os.path.dirname(py), "pythonw.exe")
        if os.path.exists(pyw):
            py = pyw
        script = os.path.abspath(__file__)
        cmdline = '"%s" -u "%s" --agent --port %d' % (py, script, int(port))
        cmdbuf = ctypes.create_unicode_buffer(cmdline)
        env = ctypes.c_void_p()
        env_ok = bool(_uenv.CreateEnvironmentBlock(ctypes.byref(env), token, False))
        si = _STARTUPINFOW()
        si.cb = ctypes.sizeof(_STARTUPINFOW)
        si.lpDesktop = "winsta0\\default"
        pi = _PROCESS_INFORMATION()
        create_unicode_environment = 0x00000400
        create_no_window = 0x08000000
        flags = create_unicode_environment | create_no_window
        try:
            ok = _adv.CreateProcessAsUserW(
                token, py, cmdbuf, None, None, False, flags,
                env.value if env_ok else None, os.path.dirname(script),
                ctypes.byref(si), ctypes.byref(pi))
            if not ok:
                return False, "在会话 %d（用户 %s）中启动远程控制代理失败（错误 %d）" % (
                    sid, user or "?", ctypes.get_last_error())
            _k32.CloseHandle(pi.hThread)
            _k32.CloseHandle(pi.hProcess)
            return True, ""
        finally:
            if env_ok:
                _uenv.DestroyEnvironmentBlock(env)
else:
    def _spawn_agent(port):
        return False, "当前平台不支持桌面代理"


class _AgentHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ServerMonitorAgent"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except Exception:
            pass

    def do_GET(self):
        _AGENT_LAST_ACTIVE[0] = time.time()
        try:
            parsed = urlparse(self.path)
        except Exception:
            return self._json({"ok": False, "error": "bad request"}, 400)
        path = parsed.path
        qs = parse_qs(parsed.query)
        if path == "/ping":
            return self._json({"ok": True, "pid": os.getpid(), "session": _my_session_id(),
                               "user": os.environ.get("USERNAME") or os.environ.get("USER") or "",
                               "build": AGENT_BUILD, "port": self.server.server_address[1]})
        if path == "/api/remote":
            refresh = (qs.get("refresh") or ["0"])[0] in ("1", "true", "yes")
            return self._json(info(refresh=refresh))
        if path == "/ws/remote":
            ws = _ws_upgrade(self)
            if ws is None:
                return self._json({"ok": False, "error": "websocket upgrade required"}, 400)
            _serve_remote_ws(ws)
            return None
        if path == "/quit":
            self._json({"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return None
        return self._json({"ok": False, "error": "not found"}, 404)


def run_agent(port=None):
    port = int(port or AGENT_PORT)
    _AGENT_LAST_ACTIVE[0] = time.time()

    def _idle_watch(server):
        while True:
            time.sleep(20.0)
            if time.time() - _AGENT_LAST_ACTIVE[0] > AGENT_IDLE:
                try:
                    server.shutdown()
                except Exception:
                    pass
                return

    try:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", port), _AgentHandler)
    except OSError:
        return 2
    server.daemon_threads = True
    threading.Thread(target=_idle_watch, args=(server,), name="agent-idle", daemon=True).start()
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        try:
            server.server_close()
        except Exception:
            pass
    return 0


def _agent_main():
    port = AGENT_PORT
    argv = sys.argv[1:]
    for i, a in enumerate(argv):
        if a == "--port" and i + 1 < len(argv):
            try:
                port = int(argv[i + 1])
            except ValueError:
                pass
    start = None
    try:
        base = os.path.dirname(os.path.abspath(__file__))
        logdir = os.path.join(base, "logs")
        os.makedirs(logdir, exist_ok=True)
        logpath = os.path.join(logdir, "remote_agent.log")
        # 简单控制日志大小
        try:
            if os.path.getsize(logpath) > 2 * 1024 * 1024:
                os.replace(logpath, logpath + ".1")
        except OSError:
            pass
        fh = open(logpath, "a", encoding="utf-8", buffering=1)
        sys.stdout = fh
        sys.stderr = fh
        start = "%s agent start pid=%d session=%s user=%s port=%d build=%s" % (
            time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid(), _my_session_id(),
            os.environ.get("USERNAME") or "", port, AGENT_BUILD)
        print(start)
    except Exception:
        pass
    code = run_agent(port)
    if start is not None:
        try:
            print("%s agent exit code=%d" % (time.strftime("%Y-%m-%d %H:%M:%S"), code))
        except Exception:
            pass
    return code


# ----------------------------------------------------------------------------
# WebSocket 入口
# ----------------------------------------------------------------------------


def _ws_upgrade(handler):
    """完成 WebSocket 握手，返回 desktop_api._WS；失败返回 None。"""
    key = handler.headers.get("Sec-WebSocket-Key")
    if not key:
        return None
    try:
        import desktop_api
    except Exception:
        return None
    accept = base64.b64encode(hashlib.sha1((key + desktop_api.WS_GUID).encode("ascii")).digest()).decode("ascii")
    resp = ("HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Accept: %s\r\n\r\n" % accept)
    sock = handler.connection
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    try:
        sock.sendall(resp.encode("ascii"))
    except OSError:
        return None
    handler.close_connection = True
    return desktop_api._WS(sock, handler.rfile)


def _serve_remote_ws(ws, handler_guard=None):
    session = _RemoteSession(ws)
    try:
        session.run()
    except Exception:
        try:
            ws.send_text(json.dumps({"type": "error", "error": "远程桌面会话异常中断"}))
        except Exception:
            pass
    finally:
        try:
            ws.send_close()
        except Exception:
            pass


def _ws_client_send(sock, opcode, payload):
    """以客户端身份发送一帧（必须掩码）。"""
    mask = os.urandom(4)
    n = len(payload)
    b1 = 0x80 | opcode
    if n < 126:
        header = bytes([b1, 0x80 | n])
    elif n < 65536:
        header = bytes([b1, 0x80 | 126]) + n.to_bytes(2, "big")
    else:
        header = bytes([b1, 0x80 | 127]) + n.to_bytes(8, "big")
    if n:
        masked = bytes(payload[i] ^ mask[i & 3] for i in range(n))
    else:
        masked = b""
    sock.sendall(header + mask + masked)


def _proxy_ws(handler):
    """把浏览器的 /ws/remote 连接代理到交互式会话里的代理进程。"""
    agent = ensure_agent()
    if not agent.get("ok"):
        msg = json.dumps({"type": "error", "fatal": True, "error": "远程桌面不可用",
                          "hint": agent.get("error") or ""}, ensure_ascii=False).encode("utf-8")
        try:
            handler.send_response(503)
            handler.send_header("Content-Type", "application/json; charset=utf-8")
            handler.send_header("Content-Length", str(len(msg)))
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(msg)
        except Exception:
            pass
        return True
    ws = _ws_upgrade(handler)
    if ws is None:
        return False
    try:
        import desktop_api
    except Exception:
        return True
    port = AGENT_PORT
    try:
        up = socket.create_connection(("127.0.0.1", port), timeout=5.0)
    except Exception as exc:
        try:
            ws.send_text(json.dumps({"type": "error", "fatal": True,
                                     "error": "无法连接远程控制代理：%s" % exc}, ensure_ascii=False))
            ws.send_close()
        except Exception:
            pass
        return True
    try:
        up.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    up.settimeout(None)
    rfile = None
    try:
        ckey = base64.b64encode(os.urandom(16)).decode("ascii")
        req = ("GET /ws/remote HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (port, ckey))
        up.sendall(req.encode("ascii"))
        rfile = up.makefile("rb")
        status = rfile.readline()
        if b" 101 " not in status:
            raise RuntimeError("代理握手失败：%s" % status.decode("latin-1", "replace").strip()[:60])
        while True:
            line = rfile.readline()
            if line in (b"\r\n", b"\n", b""):
                break
    except Exception as exc:
        try:
            ws.send_text(json.dumps({"type": "error", "fatal": True,
                                     "error": "远程控制代理握手失败：%s" % exc}, ensure_ascii=False))
            ws.send_close()
        except Exception:
            pass
        try:
            up.close()
        except Exception:
            pass
        return True

    upstream = desktop_api._WS(up, rfile)
    finished = threading.Event()

    def _browser_to_agent():
        try:
            while True:
                op, payload = ws.read_frame()
                if op is None or op == 0x8:
                    break
                if op == 0x9:
                    try:
                        ws._send_frame(0xA, payload)
                    except Exception:
                        pass
                    continue
                if op == 0xA:
                    continue
                _ws_client_send(up, op, payload)
        except Exception:
            pass
        finally:
            finished.set()
            try:
                up.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass

    def _agent_to_browser():
        try:
            while True:
                op, payload = upstream.read_frame()
                if op is None or op == 0x8:
                    break
                if op == 0x9:
                    try:
                        _ws_client_send(up, 0xA, payload)
                    except Exception:
                        pass
                    continue
                if op == 0xA:
                    continue
                try:
                    ws._send_frame(op, payload)
                except Exception:
                    break
        except Exception:
            pass
        finally:
            finished.set()
            try:
                ws.send_close()
            except Exception:
                pass
            try:
                ws.sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass

    t = threading.Thread(target=_browser_to_agent, name="remote-proxy-up", daemon=True)
    t.start()
    _agent_to_browser()
    finished.wait(2.0)
    try:
        up.close()
    except Exception:
        pass
    return True


def handle_ws_remote(handler):
    """处理 /ws/remote WebSocket 升级；返回 True 表示已接管连接。"""
    if _is_session0():
        return _proxy_ws(handler)
    ws = _ws_upgrade(handler)
    if ws is None:
        return False
    _serve_remote_ws(ws)
    return True


# ----------------------------------------------------------------------------
# 自测：python remote_desktop.py [--bench]
# ----------------------------------------------------------------------------

if __name__ == "__main__":
    if "--agent" in sys.argv:
        sys.exit(_agent_main())
    import pprint
    pprint.pprint(info(refresh=True))
    if "--bench" in sys.argv:
        cap = prepare_capture()
        try:
            for scale in (0.35, 0.5, 0.65, 0.75):
                n = 5
                sizes = []
                times = []
                enc_times = []
                for _ in range(n):
                    t0 = time.time()
                    frame = cap.grab(0, scale)
                    t1 = time.time()
                    data, mime = cap.encode(frame, 70)
                    t2 = time.time()
                    sizes.append(len(data))
                    times.append((t1 - t0) * 1000)
                    enc_times.append((t2 - t1) * 1000)
                print("scale=%.2f %dx%d grab=%.1fms encode=%.1fms size=%.0fKB (%s)" % (
                    scale, frame["w"], frame["h"], sum(times) / n, sum(enc_times) / n,
                    sum(sizes) / n / 1024.0, mime))
        finally:
            cap.close()
