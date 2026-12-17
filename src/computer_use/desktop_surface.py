"""First-class full-desktop surface target for unrestricted cross-window operation on Windows."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from functools import cache
import os

from src.runtime_cancellation import raise_if_cancel_requested
from . import windows_input as inputs
from .contracts import ComputerUseError, PointerFeedback, PointerPoint, integer
from .windows_capture import _BI_RGB, _BitmapInfo, _BitmapInfoHeader, _DIB_RGB_COLORS, _DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, _win32_apis


@cache
def _desktop_gdi_apis():
    user32, gdi32, _ = _win32_apis()
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    gdi32.BitBlt.argtypes = [
        wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD,
    ]
    gdi32.BitBlt.restype = wintypes.BOOL
    return user32, gdi32

DESKTOP_WINDOW_ID = 0
DESKTOP_APP_ID = 'desktop:screen'
DESKTOP_PROCESS_STARTED = '1970-01-01T00:00:00+00:00'

_SM_CXSCREEN = 0
_SM_CYSCREEN = 1
_SRCCOPY = 0x00CC0020
_CAPTUREBLT = 0x40000000


def is_desktop_target(window: dict | None) -> bool:
    return (
        isinstance(window, dict)
        and window.get('id') == DESKTOP_WINDOW_ID
        and window.get('app') == DESKTOP_APP_ID
    )


def desktop_target(
    *,
    foreground_title: str = '',
    foreground_id: int = 0,
    monitor_rect: tuple[int, int, int, int] | list[int] | None = None,
) -> dict:
    title = f'Desktop | Active: {foreground_title}' if foreground_title else 'Desktop (Free Mode)'
    target = {
        'id': DESKTOP_WINDOW_ID,
        'app': DESKTOP_APP_ID,
        'pid': 0,
        'process_started': DESKTOP_PROCESS_STARTED,
        'title': title,
        'class_name': 'DesktopScreen',
        'owner_id': 0,
        'thread_id': 0,
        'is_foreground': True,
        'enabled': True,
        'no_activate': False,
        'is_tool_window': False,
        'scope': 'desktop',
        'foreground_id': int(foreground_id or 0),
    }
    if monitor_rect is not None and len(monitor_rect) == 4:
        target['monitor_rect'] = [int(v) for v in monitor_rect]
    return target


def _active_monitor_rects() -> list[tuple[int, int, int, int]]:
    import win32api
    user32, _ = _desktop_gdi_apis()
    previous_dpi = user32.SetThreadDpiAwarenessContext(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
    try:
        return [tuple(int(v) for v in info[2]) for info in win32api.EnumDisplayMonitors()]
    finally:
        if previous_dpi:
            user32.SetThreadDpiAwarenessContext(previous_dpi)


def monitor_rect_for_hwnd(hwnd: int = 0) -> tuple[int, int, int, int]:
    if os.name != 'nt':
        raise ComputerUseError('Desktop screen capture requires Windows.')
    if not hwnd:
        return primary_screen_rect()
    import win32api
    import win32con
    user32, _ = _desktop_gdi_apis()
    previous_dpi = user32.SetThreadDpiAwarenessContext(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
    try:
        hmon = win32api.MonitorFromWindow(int(hwnd), win32con.MONITOR_DEFAULTTOPRIMARY)
        rect = tuple(int(v) for v in win32api.GetMonitorInfo(hmon)['Monitor'])
    except Exception:
        rect = primary_screen_rect()
    finally:
        if previous_dpi:
            user32.SetThreadDpiAwarenessContext(previous_dpi)
    if rect[2] - rect[0] <= 0 or rect[3] - rect[1] <= 0:
        return primary_screen_rect()
    return rect


def resolve_desktop_target(
    *,
    preferred_hwnd: int = 0,
    keep_monitor_rect: tuple[int, int, int, int] | list[int] | None = None,
) -> dict:
    if os.name != 'nt':
        return desktop_target(monitor_rect=keep_monitor_rect)
    import win32gui
    fg = win32gui.GetForegroundWindow() or 0
    fg_title = ''
    if fg:
        try:
            fg_title = win32gui.GetWindowText(fg) or ''
        except Exception:
            fg_title = ''
    if keep_monitor_rect is not None and len(keep_monitor_rect) == 4:
        rect = tuple(int(v) for v in keep_monitor_rect)
    else:
        rect = monitor_rect_for_hwnd(preferred_hwnd or fg)
    return desktop_target(foreground_title=fg_title[:80], foreground_id=fg, monitor_rect=rect)


def desktop_rect(window: dict | None = None) -> tuple[int, int, int, int]:
    """Return the exact physical bounds for a desktop surface (supporting multi-monitor setups)."""
    raw = window.get('monitor_rect') if isinstance(window, dict) else None
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        candidate = tuple(int(v) for v in raw)
        if candidate in _active_monitor_rects():
            return candidate
    return primary_screen_rect()


def primary_screen_rect() -> tuple[int, int, int, int]:
    if os.name != 'nt':
        raise ComputerUseError('Desktop screen capture requires Windows.')
    user32, _ = _desktop_gdi_apis()
    previous_dpi = user32.SetThreadDpiAwarenessContext(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
    try:
        width = int(user32.GetSystemMetrics(_SM_CXSCREEN))
        height = int(user32.GetSystemMetrics(_SM_CYSCREEN))
    finally:
        if previous_dpi:
            user32.SetThreadDpiAwarenessContext(previous_dpi)
    if width <= 0 or height <= 0:
        raise ComputerUseError(f'Primary screen has invalid bounds ({width}x{height}).')
    return (0, 0, width, height)


def capture_desktop_rect(rect: tuple[int, int, int, int], cancel):
    if os.name != 'nt':
        raise ComputerUseError('Desktop screen capture requires Windows.')
    raise_if_cancel_requested(cancel)
    from PIL import Image

    left, top, right, bottom = rect
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0:
        raise ComputerUseError(f'Desktop capture rect is empty ({width}x{height}).')

    user32, gdi32 = _desktop_gdi_apis()
    previous_dpi = user32.SetThreadDpiAwarenessContext(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
    hdc_screen = hdc_mem = hbitmap = prev_obj = None
    try:
        hdc_screen = user32.GetDC(0)
        if not hdc_screen:
            raise ComputerUseError('Cannot acquire desktop screen DC.')
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        if not hdc_mem:
            raise ComputerUseError('Cannot create compatible DC for desktop capture.')
        info = _BitmapInfo()
        info.bmiHeader.biSize = ctypes.sizeof(_BitmapInfoHeader)
        info.bmiHeader.biWidth = width
        info.bmiHeader.biHeight = -height
        info.bmiHeader.biPlanes = 1
        info.bmiHeader.biBitCount = 32
        info.bmiHeader.biCompression = _BI_RGB
        bits = ctypes.c_void_p()
        hbitmap = gdi32.CreateDIBSection(hdc_mem, ctypes.byref(info), _DIB_RGB_COLORS, ctypes.byref(bits), None, 0)
        if not hbitmap or not bits.value:
            raise ComputerUseError('Cannot allocate DIB section for desktop capture.')
        prev_obj = gdi32.SelectObject(hdc_mem, hbitmap)
        if not prev_obj:
            raise ComputerUseError('Cannot select bitmap for desktop capture.')
        if not gdi32.BitBlt(hdc_mem, 0, 0, width, height, hdc_screen, left, top, _SRCCOPY | _CAPTUREBLT):
            raise ComputerUseError(f'BitBlt desktop capture failed: {ctypes.WinError(ctypes.get_last_error())}')
        raw = ctypes.string_at(bits.value, width * height * 4)
        return Image.frombuffer('RGB', (width, height), raw, 'raw', 'BGRX', 0, 1).copy()
    finally:
        if prev_obj and hdc_mem:
            gdi32.SelectObject(hdc_mem, prev_obj)
        if hbitmap:
            gdi32.DeleteObject(hbitmap)
        if hdc_mem:
            gdi32.DeleteDC(hdc_mem)
        if hdc_screen:
            user32.ReleaseDC(0, hdc_screen)
        if previous_dpi:
            user32.SetThreadDpiAwarenessContext(previous_dpi)


def observe_desktop(backend) -> dict:
    backend._desktop_available()
    state: dict = {
        'accessibility': None,
        'elements': [],
        'focus': None,
        'root_id': None,
        'native_focus': None,
        'related_windows': [],
        'transient_windows': [],
        'z_order': {DESKTOP_WINDOW_ID: 0},
    }
    if os.name == 'nt':
        import win32gui
        state['pointer_screen'] = win32gui.GetCursorPos()
    return state


def act_desktop(backend, observation, action: str, args: dict, cancel) -> PointerFeedback | None:
    """Execute unrestricted cross-window desktop input guarded by cancellation and active desktop."""
    import win32api

    raise_if_cancel_requested(cancel)
    if args.get('no_activate') or action in ('set_value', 'perform_secondary_action'):
        raise ComputerUseError('Background UIA actions require a specific window target, not desktop scope.')
    if args.get('element_index') is not None:
        raise ComputerUseError('Desktop scope uses visual coordinates; select a specific window for element_index.')

    rect = desktop_rect(observation.window)
    if rect != observation.rect:
        raise ComputerUseError('Desktop resolution changed; observe again.')
    allowed_rects = [rect]
    if os.name == 'nt':
        try:
            active = _active_monitor_rects()
            if active:
                allowed_rects = active
        except Exception:
            allowed_rects = [rect]

    def guard(point=None):
        raise_if_cancel_requested(cancel)
        backend._desktop_available()
        if point is not None and not any(
            r[0] <= point[0] < r[2] and r[1] <= point[1] < r[3]
            for r in allowed_rects
        ):
            raise ComputerUseError('Input point is outside desktop bounds.')

    def point(x_key='x', y_key='y'):
        x = integer(args.get(x_key), x_key, 0, rect[2] - rect[0] - 1)
        y = integer(args.get(y_key), y_key, 0, rect[3] - rect[1] - 1)
        return rect[0] + x, rect[1] + y

    guard()
    if action == 'click':
        click_point = point()
        inputs.click(
            click_point,
            args.get('mouse_button', 'left'),
            args.get('click_count', 1),
            cancel,
            guard,
            sample_across_frames=True,
        )
        return PointerFeedback((PointerPoint('click', *click_point),))
    if action == 'move':
        move_point = point()
        inputs.move(move_point, cancel, guard, duration_ms=args.get('duration_ms'))
        return PointerFeedback((PointerPoint('move', *move_point),))
    if action == 'drag':
        start, end = point('from_x', 'from_y'), point('to_x', 'to_y')
        inputs.drag(start, end, args.get('duration_ms', 250), cancel, guard)
        return PointerFeedback((PointerPoint('start', *start), PointerPoint('end', *end)))
    if action == 'scroll':
        scroll_point = point()
        guard(scroll_point)
        inputs.move_cursor(scroll_point)
        for key, flag, sign in [('scrollY', 0x800, -1), ('scrollX', 0x1000, 1)]:
            value = integer(args.get(key, 0), key, -12000, 12000)
            if value:
                inputs.verify_cursor(scroll_point, guard)
                inputs.mouse_event(flag, value * sign)
        return PointerFeedback((PointerPoint('scroll', *scroll_point),))
    if action == 'type_text':
        inputs.literal_text(args.get('text'), cancel, guard)
        return None
    if action == 'press_key':
        inputs.chord(args.get('key'), cancel, guard,
                     sample_across_frames=True,
                     is_down=lambda vk: bool(win32api.GetAsyncKeyState(vk) & 0x8000))
        return None
    raise ComputerUseError(f'Unsupported desktop action: {action}')
