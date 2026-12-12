"""Screenshots of another program's window (Reimagine mode). Win32 through ctypes: no extra packages,
and it works on x64 and ARM64 alike.

PrintWindow with PW_RENDERFULLCONTENT draws a window even while other windows cover it (browsers,
VLC, mpv and most modern players). A minimized window can't be drawn. DRM video (Netflix and
the like) comes out black by design. Windows titled "Qwenematics" are left out of the list:
reimagining our own viewer would feed the output back in.
"""
from __future__ import annotations

import ctypes
import io
import os
import sys
from ctypes import wintypes as w
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

EXCLUDE_TITLE = "qwenematics"
SKIP_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
MAX_EDGE = 1280            # captures are scaled down to this: Qwen sees 768 px anyway
DARK = 24                  # a pixel this dark (of 255) counts as black for bars and black frames


class WinshotError(Exception):
    pass


@dataclass
class Grab:
    png: bytes
    width: int
    height: int
    black: bool


if sys.platform == "win32":
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    dwmapi = ctypes.WinDLL("dwmapi")

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", w.DWORD), ("biWidth", w.LONG), ("biHeight", w.LONG), ("biPlanes", w.WORD),
                    ("biBitCount", w.WORD), ("biCompression", w.DWORD), ("biSizeImage", w.DWORD),
                    ("biXPelsPerMeter", w.LONG), ("biYPelsPerMeter", w.LONG), ("biClrUsed", w.DWORD),
                    ("biClrImportant", w.DWORD)]

    WNDENUMPROC = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    _sig = [
        (user32.EnumWindows, [WNDENUMPROC, w.LPARAM], w.BOOL),
        (user32.IsWindow, [w.HWND], w.BOOL),
        (user32.IsWindowVisible, [w.HWND], w.BOOL),
        (user32.IsIconic, [w.HWND], w.BOOL),
        (user32.GetWindow, [w.HWND, w.UINT], w.HWND),
        (user32.GetWindowLongW, [w.HWND, ctypes.c_int], w.LONG),
        (user32.GetWindowTextLengthW, [w.HWND], ctypes.c_int),
        (user32.GetWindowTextW, [w.HWND, w.LPWSTR, ctypes.c_int], ctypes.c_int),
        (user32.GetClassNameW, [w.HWND, w.LPWSTR, ctypes.c_int], ctypes.c_int),
        (user32.GetWindowThreadProcessId, [w.HWND, ctypes.POINTER(w.DWORD)], w.DWORD),
        (user32.GetClientRect, [w.HWND, ctypes.POINTER(w.RECT)], w.BOOL),
        (user32.GetWindowRect, [w.HWND, ctypes.POINTER(w.RECT)], w.BOOL),
        (user32.ClientToScreen, [w.HWND, ctypes.POINTER(w.POINT)], w.BOOL),
        (user32.WindowFromPoint, [w.POINT], w.HWND),
        (user32.GetAncestor, [w.HWND, w.UINT], w.HWND),
        (user32.GetDC, [w.HWND], w.HDC),
        (user32.GetWindowDC, [w.HWND], w.HDC),
        (user32.ReleaseDC, [w.HWND, w.HDC], ctypes.c_int),
        (user32.PrintWindow, [w.HWND, w.HDC, w.UINT], w.BOOL),
        (gdi32.CreateCompatibleDC, [w.HDC], w.HDC),
        (gdi32.CreateDIBSection, [w.HDC, ctypes.c_void_p, w.UINT, ctypes.POINTER(ctypes.c_void_p), w.HANDLE, w.DWORD],
                                 w.HBITMAP),
        (gdi32.SelectObject, [w.HDC, w.HGDIOBJ], w.HGDIOBJ),
        (gdi32.BitBlt, [w.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.HDC, ctypes.c_int,
                        ctypes.c_int, w.DWORD], w.BOOL),
        (gdi32.DeleteObject, [w.HGDIOBJ], w.BOOL),
        (gdi32.DeleteDC, [w.HDC], w.BOOL),
        (gdi32.GdiFlush, [], w.BOOL),
        (kernel32.OpenProcess, [w.DWORD, w.BOOL, w.DWORD], w.HANDLE),
        (kernel32.QueryFullProcessImageNameW, [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)], w.BOOL),
        (kernel32.CloseHandle, [w.HANDLE], w.BOOL),
        (dwmapi.DwmGetWindowAttribute, [w.HWND, w.DWORD, ctypes.c_void_p, w.DWORD], ctypes.c_long),
    ]
    for _f, _a, _r in _sig:
        _f.argtypes, _f.restype = _a, _r

GW_OWNER, GWL_EXSTYLE, WS_EX_TOOLWINDOW, GA_ROOT = 4, -20, 0x80, 2
DWMWA_CLOAKED, PW_RENDERFULLCONTENT, SRCCOPY = 14, 2, 0x00CC0020
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_dpi_done = False


def available() -> bool:
    return sys.platform == "win32"


def _dpi():
    """Real pixels on scaled displays (otherwise rects come back in 96-dpi units)."""
    global _dpi_done
    if not _dpi_done:
        _dpi_done = True
        try:
            user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))     # per-monitor v2
        except Exception:
            pass


def _text(fn, hwnd, n=512) -> str:
    buf = ctypes.create_unicode_buffer(n)
    fn(hwnd, buf, n)
    return buf.value


def _exe(pid: int) -> str:
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf, size = ctypes.create_unicode_buffer(1024), w.DWORD(1024)
        return Path(buf.value).name if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)) else ""
    finally:
        kernel32.CloseHandle(h)


def _client_size(hwnd) -> tuple[int, int]:
    rc = w.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(rc))
    return rc.right - rc.left, rc.bottom - rc.top


def list_windows() -> list[dict]:
    """Top-level windows a person would call an app: visible, titled, not cloaked, not ours."""
    if not available():
        return []
    _dpi()
    me, out = os.getpid(), []

    def each(hwnd, _):
        try:
            if not user32.IsWindowVisible(hwnd) or user32.GetWindow(hwnd, GW_OWNER):
                return True
            if user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
                return True
            if user32.GetWindowTextLengthW(hwnd) <= 0 or _text(user32.GetClassNameW, hwnd, 256) in SKIP_CLASSES:
                return True
            cloaked = w.DWORD()
            if dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0 \
                    and cloaked.value:
                return True                       # on another virtual desktop, or a suspended UWP app
            pid = w.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            title = _text(user32.GetWindowTextW, hwnd)
            if pid.value == me or EXCLUDE_TITLE in title.lower():
                return True
            cw, ch = _client_size(hwnd)
            iconic = bool(user32.IsIconic(hwnd))
            if not iconic and (cw < 32 or ch < 32):
                return True
            out.append({"hwnd": int(hwnd), "title": title, "exe": _exe(pid.value), "pid": pid.value,
                        "width": cw, "height": ch, "minimized": iconic})
        except Exception:
            pass
        return True

    user32.EnumWindows(WNDENUMPROC(each), 0)
    return out


def find(windows: list[dict], exe: str | None, title: str | None) -> dict | None:
    """The remembered window again: same program and title, else the same program."""
    return next((x for x in windows if x["exe"] == exe and x["title"] == title), None) or \
        next((x for x in windows if exe and x["exe"] == exe), None)


def _bitmap(width: int, height: int, paint) -> Image.Image:
    """A 32-bit top-down DIB of the given size, filled by paint(hdc), as an RGB image."""
    screen = user32.GetDC(None)
    mem = gdi32.CreateCompatibleDC(screen)
    bih = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
    bits = ctypes.c_void_p()
    bmp = gdi32.CreateDIBSection(screen, ctypes.byref(bih), 0, ctypes.byref(bits), None, 0)
    if not bmp:
        gdi32.DeleteDC(mem)
        user32.ReleaseDC(None, screen)
        raise WinshotError(f"couldn't make a {width}x{height} bitmap")
    old = gdi32.SelectObject(mem, bmp)
    try:
        ok = paint(mem, screen)
        gdi32.GdiFlush()
        data = ctypes.string_at(bits, width * height * 4)
    finally:
        gdi32.SelectObject(mem, old)
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mem)
        user32.ReleaseDC(None, screen)
    if not ok:
        raise WinshotError("Windows refused to draw the window")
    return Image.frombuffer("RGB", (width, height), data, "raw", "BGRX", 0, 1).copy()


def _is_black(im: Image.Image) -> bool:
    return im.convert("L").resize((64, 36), Image.BOX).getextrema()[1] < DARK


def trim_bars(im: Image.Image) -> Image.Image:
    """Crop black letterbox/pillarbox edges: whole rows and columns with no pixel brighter than DARK."""
    import numpy as np
    g = np.asarray(im.convert("L"))
    rows, cols = np.flatnonzero(g.max(axis=1) >= DARK), np.flatnonzero(g.max(axis=0) >= DARK)
    if not len(rows) or not len(cols):
        return im
    t, b, l, r = rows[0], rows[-1] + 1, cols[0], cols[-1] + 1
    if (r - l) < im.width * 0.4 or (b - t) < im.height * 0.4:
        return im                                  # a dark scene, not bars
    if (r - l) * (b - t) > im.width * im.height * 0.97:
        return im
    return im.crop((int(l), int(t), int(r), int(b)))


def apply_crop(im: Image.Image, crop: dict | None) -> Image.Image:
    """crop = {x, y, w, h} as fractions of the client area (the video's part of a player or a page)."""
    if not crop:
        return im
    x, y = (max(0.0, min(1.0, float(crop.get(k, 0)))) for k in ("x", "y"))
    cw, ch = (max(0.0, min(1.0 - o, float(crop.get(k, 1)))) for k, o in (("w", x), ("h", y)))
    box = (round(x * im.width), round(y * im.height), round((x + cw) * im.width), round((y + ch) * im.height))
    return im.crop(box) if box[2] - box[0] >= 16 and box[3] - box[1] >= 16 else im


def capture(hwnd: int, trim: bool = True, crop: dict | None = None) -> Grab:
    """The window's client area (or the crop of it) as PNG bytes. Raises WinshotError for a closed or minimized window."""
    if not available():
        raise WinshotError("window capture needs Windows")
    _dpi()
    if not user32.IsWindow(hwnd):
        raise WinshotError("the window was closed: pick it again")
    if user32.IsIconic(hwnd):
        raise WinshotError("the window is minimized: restore it (it can sit behind other windows)")
    wr = w.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(wr))
    ww, wh = wr.right - wr.left, wr.bottom - wr.top
    cw, ch = _client_size(hwnd)
    org = w.POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(org))
    if ww <= 0 or wh <= 0 or cw <= 0 or ch <= 0:
        raise WinshotError("the window has no visible area")
    whole = _bitmap(ww, wh, lambda mem, _: user32.PrintWindow(hwnd, mem, PW_RENDERFULLCONTENT))
    dx, dy = org.x - wr.left, org.y - wr.top
    im = whole.crop((dx, dy, dx + cw, dy + ch))
    if _is_black(im) and _on_top(hwnd, org, cw, ch):
        # Some players draw video in an overlay that PrintWindow can't see; the screen can, when nothing covers it.
        im = _bitmap(cw, ch, lambda mem, screen: gdi32.BitBlt(mem, 0, 0, cw, ch, screen, org.x, org.y, SRCCOPY))
    im = apply_crop(im, crop)
    black = _is_black(im)
    if trim and not black:
        im = trim_bars(im)
    k = min(1.0, MAX_EDGE / max(im.size))
    if k < 1:
        im = im.resize((round(im.width * k), round(im.height * k)), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "PNG", compress_level=1)
    return Grab(buf.getvalue(), im.width, im.height, black)


def _on_top(hwnd, org, cw, ch) -> bool:
    """Whether the window owns the screen at its client centre (so a screen grab shows it, not a cover)."""
    at = user32.WindowFromPoint(w.POINT(org.x + cw // 2, org.y + ch // 2))
    return bool(at) and user32.GetAncestor(at, GA_ROOT) == hwnd
