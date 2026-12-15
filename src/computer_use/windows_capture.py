"""Capture an exact HWND via Win32 PrintWindow (DWM full-content), without OpenCV/WGC."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from functools import cache
import os
import threading
import time

from src.runtime_cancellation import raise_if_cancel_requested
from src.tool.tool_tasks import report_tool_progress
from .contracts import ComputerUseError

_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_PW_RENDERFULLCONTENT = 2
_DIB_RGB_COLORS = 0
_BI_RGB = 0


class _BitmapInfoHeader(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BitmapInfo(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BitmapInfoHeader),
        ("bmiColors", wintypes.DWORD * 3),
    ]


@cache
def _win32_apis():
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    dwmapi = ctypes.WinDLL("dwmapi")

    user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetWindowDC.argtypes = [wintypes.HWND]
    user32.GetWindowDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int
    user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    user32.PrintWindow.restype = wintypes.BOOL

    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL
    gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(_BitmapInfo),
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE,
        wintypes.DWORD,
    ]
    gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL

    dwmapi.DwmGetWindowAttribute.argtypes = [
        wintypes.HWND,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
    return user32, gdi32, dwmapi


def _capture_hwnd_sync(hwnd: int):
    if os.name != "nt":
        raise ComputerUseError("Window capture requires Windows.")
    from PIL import Image

    user32, gdi32, dwmapi = _win32_apis()
    previous_dpi = user32.SetThreadDpiAwarenessContext(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
    try:
        if not user32.IsWindow(hwnd):
            raise ComputerUseError("Window closed before a frame was captured.")
        if user32.IsIconic(hwnd):
            raise ComputerUseError("Window is minimized; activate it and observe again.")

        window_rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(window_rect)):
            raise ComputerUseError(
                f"Cannot read window bounds for id={hwnd}: {ctypes.WinError(ctypes.get_last_error())}"
            )
        width = window_rect.right - window_rect.left
        height = window_rect.bottom - window_rect.top
        if width <= 0 or height <= 0:
            raise ComputerUseError(f"Window id={hwnd} has empty bounds ({width}x{height}).")

        frame_rect = wintypes.RECT()
        dwm_hr = dwmapi.DwmGetWindowAttribute(
            hwnd,
            _DWMWA_EXTENDED_FRAME_BOUNDS,
            ctypes.byref(frame_rect),
            ctypes.sizeof(frame_rect),
        )

        hdc_window = None
        hdc_mem = None
        hbitmap = None
        previous_obj = None
        try:
            hdc_window = user32.GetWindowDC(hwnd)
            if not hdc_window:
                raise ComputerUseError(f"Cannot acquire device context for window id={hwnd}.")
            hdc_mem = gdi32.CreateCompatibleDC(hdc_window)
            if not hdc_mem:
                raise ComputerUseError(f"Cannot create compatible DC for window id={hwnd}.")

            bitmap_info = _BitmapInfo()
            bitmap_info.bmiHeader.biSize = ctypes.sizeof(_BitmapInfoHeader)
            bitmap_info.bmiHeader.biWidth = width
            bitmap_info.bmiHeader.biHeight = -height  # top-down DIB
            bitmap_info.bmiHeader.biPlanes = 1
            bitmap_info.bmiHeader.biBitCount = 32
            bitmap_info.bmiHeader.biCompression = _BI_RGB

            bits = ctypes.c_void_p()
            hbitmap = gdi32.CreateDIBSection(
                hdc_mem,
                ctypes.byref(bitmap_info),
                _DIB_RGB_COLORS,
                ctypes.byref(bits),
                None,
                0,
            )
            if not hbitmap or not bits.value:
                raise ComputerUseError(f"Cannot allocate capture bitmap for window id={hwnd}.")
            previous_obj = gdi32.SelectObject(hdc_mem, hbitmap)
            if not previous_obj:
                raise ComputerUseError(f"Cannot select capture bitmap for window id={hwnd}.")

            if not user32.PrintWindow(hwnd, hdc_mem, _PW_RENDERFULLCONTENT):
                raise ComputerUseError(
                    f"PrintWindow cannot capture window id={hwnd}. "
                    'For a visible popup/tool window, request get_window_state with '
                    'capture_mode="visible_region" to inspect its on-screen rectangle.'
                )
            raw = ctypes.string_at(bits.value, width * height * 4)
            image = Image.frombuffer("RGB", (width, height), raw, "raw", "BGRX", 0, 1).copy()
        finally:
            if previous_obj and hdc_mem:
                gdi32.SelectObject(hdc_mem, previous_obj)
            if hbitmap:
                gdi32.DeleteObject(hbitmap)
            if hdc_mem:
                gdi32.DeleteDC(hdc_mem)
            if hdc_window:
                user32.ReleaseDC(hwnd, hdc_window)

        if dwm_hr == 0:
            crop_left = max(0, frame_rect.left - window_rect.left)
            crop_top = max(0, frame_rect.top - window_rect.top)
            crop_right = min(width, frame_rect.right - window_rect.left)
            crop_bottom = min(height, frame_rect.bottom - window_rect.top)
            if (
                crop_right > crop_left
                and crop_bottom > crop_top
                and (crop_left, crop_top, crop_right, crop_bottom) != (0, 0, width, height)
            ):
                image = image.crop((crop_left, crop_top, crop_right, crop_bottom))
        return image
    finally:
        if previous_dpi:
            user32.SetThreadDpiAwarenessContext(previous_dpi)


def capture_window(hwnd, cancel, timeout=8):
    raise_if_cancel_requested(cancel)
    done = threading.Event()
    result = {}

    def worker():
        try:
            result["image"] = _capture_hwnd_sync(hwnd)
        except Exception as exc:
            result["error"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=worker, name=f"window-capture-{hwnd}", daemon=True)
    thread.start()

    deadline = time.monotonic() + timeout
    while not done.wait(0.05):
        raise_if_cancel_requested(cancel)
        if deadline is not None and time.monotonic() >= deadline:
            report_tool_progress(
                {
                    "state": "waiting_for_window_frame",
                    "window_id": hwnd,
                    "hint": "Check whether the window is minimized or unresponsive.",
                },
                request_report=True,
            )
            deadline = None
    raise_if_cancel_requested(cancel)
    if "error" in result:
        exc = result["error"]
        if isinstance(exc, ComputerUseError):
            raise exc
        raise ComputerUseError(f"Window capture failed: {exc}") from exc
    if "image" not in result:
        raise ComputerUseError("Window closed before a frame was captured.")
    return result["image"]
