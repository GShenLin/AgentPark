"""Native Unicode and pointer input, with guaranteed release on cancellation."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from functools import cache
import time

from src.runtime_cancellation import raise_if_cancel_requested, sleep_with_cancel
from .contracts import ComputerUseError, integer
from .input_send_telemetry import record_send as _record_send


ULONG_PTR = ctypes.c_size_t
AGENTPARK_INPUT_SIGNATURE = 0x41504355  # "APCU" — marks AgentPark-injected input
_MOUSEEVENTF_MOVE = 0x0001
_MOUSEEVENTF_VIRTUALDESK = 0x4000
_MOUSEEVENTF_ABSOLUTE = 0x8000
_SM_XVIRTUALSCREEN = 76
_SM_YVIRTUALSCREEN = 77
_SM_CXVIRTUALSCREEN = 78
_SM_CYVIRTUALSCREEN = 79


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [('dx', wintypes.LONG), ('dy', wintypes.LONG), ('mouseData', wintypes.DWORD),
                ('dwFlags', wintypes.DWORD), ('time', wintypes.DWORD), ('dwExtraInfo', ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [('wVk', wintypes.WORD), ('wScan', wintypes.WORD), ('dwFlags', wintypes.DWORD),
                ('time', wintypes.DWORD), ('dwExtraInfo', ULONG_PTR)]


class INPUTUNION(ctypes.Union):
    _fields_ = [('mi', MOUSEINPUT), ('ki', KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [('type', wintypes.DWORD), ('value', INPUTUNION)]


KEYS = {'ctrl': 0x11, 'control_l': 0xA2, 'control_r': 0xA3, 'control': 0x11,
        'shift': 0x10, 'shift_l': 0xA0, 'shift_r': 0xA1, 'alt': 0x12, 'alt_l': 0xA4,
        'alt_r': 0xA5, 'win': 0x5B, 'lwin': 0x5B, 'win_l': 0x5B, 'super': 0x5B,
        'meta': 0x5B, 'rwin': 0x5C, 'win_r': 0x5C, 'enter': 0x0D, 'return': 0x0D, 'tab': 9, 'escape': 0x1B,
        'esc': 0x1B, 'space': 0x20, 'backspace': 8, 'delete': 0x2E, 'insert': 0x2D,
        'left': 0x25, 'up': 0x26, 'right': 0x27, 'down': 0x28, 'home': 0x24,
        'end': 0x23, 'pageup': 0x21, 'pagedown': 0x22, 'prior': 0x21, 'next': 0x22,
        'caps_lock': 0x14, 'period': 0xBE, '.': 0xBE, 'comma': 0xBC, ',': 0xBC, 'slash': 0xBF, '/': 0xBF,
        'grave': 0xC0, 'backquote': 0xC0, 'tilde': 0xC0, 'oem_3': 0xC0, '`': 0xC0, '~': 0xC0,
        'minus': 0xBD, '-': 0xBD, 'equal': 0xBB, 'equals': 0xBB, 'plus': 0xBB, '=': 0xBB,
        'lbracket': 0xDB, 'bracketleft': 0xDB, '[': 0xDB, 'rbracket': 0xDD, 'bracketright': 0xDD, ']': 0xDD,
        'backslash': 0xDC, '\\': 0xDC, 'semicolon': 0xBA, ';': 0xBA,
        'apostrophe': 0xDE, 'quote': 0xDE, "'": 0xDE,
        'kp_add': 0x6B, 'kp_subtract': 0x6D, 'kp_multiply': 0x6A, 'kp_divide': 0x6F,
        'kp_decimal': 0x6E, 'kp_enter': 0x0D}
KEYS.update({f'f{i}': 0x6F + i for i in range(1, 25)})
KEYS.update({f'kp_{i}': 0x60 + i for i in range(10)})
BUTTONS = {'left': (2, 4), 'right': (8, 16), 'middle': (32, 64)}


@cache
def _input_api():
    api = ctypes.WinDLL('user32', use_last_error=True)
    api.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    api.SendInput.restype = wintypes.UINT
    api.GetSystemMetrics.argtypes = [ctypes.c_int]
    api.GetSystemMetrics.restype = ctypes.c_int
    return api


def _default_send(item):
    if _input_api().SendInput(1, ctypes.byref(item), ctypes.sizeof(INPUT)) != 1:
        raise ComputerUseError('Windows rejected input (check target elevation and desktop access).')


send = _default_send


def _native_input():
    if send is not _default_send:
        return None
    try:
        from src.native import computer_use as native_cu
        return native_cu
    except ImportError:
        return None


def key_event(vk=0, scan=0, flags=0):
    native_cu = _native_input()
    if native_cu is not None and native_cu.send_key_event is not None:
        try:
            _record_send('key_event', lambda: native_cu.send_key_event(int(vk), int(scan), int(flags)))
            return
        except RuntimeError as exc:
            raise ComputerUseError(str(exc)) from exc
    _record_send('key_event', lambda: send(INPUT(1, INPUTUNION(ki=KEYBDINPUT(vk, scan, flags, 0, AGENTPARK_INPUT_SIGNATURE)))))


def mouse_event(flags, data=0):
    native_cu = _native_input()
    if native_cu is not None and native_cu.send_mouse_event is not None:
        try:
            _record_send('mouse_event', lambda: native_cu.send_mouse_event(int(flags), int(data) & 0xFFFFFFFF))
            return
        except RuntimeError as exc:
            raise ComputerUseError(str(exc)) from exc
    _record_send('mouse_event', lambda: send(INPUT(0, INPUTUNION(mi=MOUSEINPUT(0, 0, data & 0xFFFFFFFF, flags, 0, AGENTPARK_INPUT_SIGNATURE)))))


def move_relative(dx: int, dy: int) -> None:
    native_cu = _native_input()
    if native_cu is not None and native_cu.send_move_relative is not None:
        try:
            _record_send('move_relative', lambda: native_cu.send_move_relative(int(dx), int(dy)))
            return
        except RuntimeError as exc:
            raise ComputerUseError(str(exc)) from exc
    _record_send('move_relative', lambda: send(INPUT(0, INPUTUNION(mi=MOUSEINPUT(dx, dy, 0, _MOUSEEVENTF_MOVE, 0, AGENTPARK_INPUT_SIGNATURE)))))


def move_cursor(point):
    """Move cursor to physical screen (x, y) via signed SendInput to distinguish it from physical input."""
    native_cu = _native_input()
    if native_cu is not None and native_cu.send_move_cursor is not None:
        try:
            _record_send('move_cursor', lambda: native_cu.send_move_cursor(int(point[0]), int(point[1])))
            return
        except RuntimeError as exc:
            raise ComputerUseError(str(exc)) from exc
    def _fallback():
        user32 = _input_api()
        vx = user32.GetSystemMetrics(_SM_XVIRTUALSCREEN)
        vy = user32.GetSystemMetrics(_SM_YVIRTUALSCREEN)
        vw = max(1, user32.GetSystemMetrics(_SM_CXVIRTUALSCREEN))
        vh = max(1, user32.GetSystemMetrics(_SM_CYVIRTUALSCREEN))
        # Map physical pixel center to [0, 65535] virtual desktop space.
        dx = round((point[0] - vx + 0.5) * 65535 / vw)
        dy = round((point[1] - vy + 0.5) * 65535 / vh)
        dx = max(0, min(65535, dx))
        dy = max(0, min(65535, dy))
        flags = _MOUSEEVENTF_MOVE | _MOUSEEVENTF_ABSOLUTE | _MOUSEEVENTF_VIRTUALDESK
        send(INPUT(0, INPUTUNION(mi=MOUSEINPUT(dx, dy, 0, flags, 0, AGENTPARK_INPUT_SIGNATURE))))
    _record_send('move_cursor', _fallback)


def literal_text(text, cancel, guard):
    if not isinstance(text, str) or not text or len(text) > 4000:
        raise ComputerUseError('text must contain 1-4000 characters')
    encoded = text.encode('utf-16-le')
    for offset in range(0, len(encoded), 2):
        raise_if_cancel_requested(cancel)
        guard()
        code = int.from_bytes(encoded[offset:offset + 2], 'little')
        key_event(scan=code, flags=4)
        try:
            raise_if_cancel_requested(cancel)
        finally:
            key_event(scan=code, flags=6)


def chord(key, cancel, guard, *, is_down=None, sample_across_frames=False):
    if not isinstance(key, str) or not key:
        raise ComputerUseError('key must be a + separated keyboard chord')
    values = []
    for name in key.lower().split('+'):
        name = name.strip()
        if name in KEYS:
            values.append(KEYS[name])
        elif len(name) == 1 and name.isascii() and name.isalnum():
            values.append(ord(name.upper()))
        else:
            raise ComputerUseError(f'Unsupported key: {name}')
    if len(values) > 8:
        raise ComputerUseError('A chord supports at most 8 keys')
    pressed = []
    try:
        for vk in values:
            raise_if_cancel_requested(cancel)
            guard()
            if is_down:
                # Physical modifiers must never turn an agent's UI key into
                # a different shortcut (e.g. Shift+Escape in a play viewport).
                modifiers = {0x10: (0x10, 0xA0, 0xA1), 0x11: (0x11, 0xA2, 0xA3),
                             0x12: (0x12, 0xA4, 0xA5), 0x5B: (0x5B,), 0x5C: (0x5C,)}
                if is_down(vk) or any(is_down(mod) and not set(pressed).intersection(group)
                                      for mod, group in modifiers.items()):
                    raise ComputerUseError('Shared key or modifier already held. Observe before retrying.')
            raise_if_cancel_requested(cancel)
            key_event(vk=vk)
            pressed.append(vk)
        # Some frame-sampled surfaces ignore a down/up pair arriving in the
        # same frame. Keep a single tap observable without delaying shortcuts.
        if sample_across_frames and len(values) == 1:
            deadline = time.perf_counter() + .040
            while (remaining := deadline - time.perf_counter()) > 0:
                raise_if_cancel_requested(cancel)
                time.sleep(min(.005, remaining))
    finally:
        for vk in reversed(pressed):
            key_event(vk=vk, flags=2)


def _path(start, end, duration, cancel, guard, *, clock=time.perf_counter, sleep=time.sleep):
    """Follow absolute 120 Hz deadlines. Skip missed samples, never the endpoint."""
    began = clock()
    frame = 1
    previous = start
    while True:
        raise_if_cancel_requested(cancel)
        remaining = began + min(frame / 120, duration) - clock()
        if remaining > 0:
            sleep(remaining)
            raise_if_cancel_requested(cancel)
        now = clock()
        progress = 1. if now >= began + duration else (now - began) / duration
        point = tuple(round(a + (b - a) * progress) for a, b in zip(start, end))
        guard(point)
        if point != previous or progress >= 1:
            raise_if_cancel_requested(cancel)
            move_cursor(point)
            previous = point
        if progress >= 1:
            return
        frame = max(frame + 1, int((clock() - began) * 120) + 1)


def move(point, cancel, guard, *, duration_ms=None):
    raise_if_cancel_requested(cancel)
    guard(point)
    if duration_ms is None:
        move_cursor(point)
        return
    import win32gui
    duration = integer(duration_ms, 'duration_ms', 50) / 1000
    start = win32gui.GetCursorPos()
    guard(start)
    if start != point:
        _path(start, point, duration, cancel, guard)


def verify_cursor(point, guard):
    """Recheck the shared cursor before a button or wheel event, not just the intended hit."""
    import win32gui
    guard(point)
    if win32gui.GetCursorPos() != point:
        raise ComputerUseError('Pointer moved off target; observe again before clicking or scrolling.')


def click(point, button, count, cancel, guard, *, sample_across_frames=False):
    import win32gui
    if button not in BUTTONS:
        raise ComputerUseError('mouse_button must be left, right, or middle')
    integer(count, 'click_count', 1, 3)
    for i in range(count):
        raise_if_cancel_requested(cancel)
        guard(point)
        if win32gui.GetCursorPos() != point:
            move_cursor(point)
        verify_cursor(point, guard)
        raise_if_cancel_requested(cancel)
        down, up = BUTTONS[button]
        mouse_event(down)
        try:
            # Frame-sampled game surfaces (e.g. 30-60fps UE5 Enhanced Input) miss
            # a down/up pair arriving within the same frame. Hold briefly without
            # crossing typical ~110ms charge-attack thresholds.
            if sample_across_frames:
                deadline = time.perf_counter() + .045
                while (remaining := deadline - time.perf_counter()) > 0:
                    raise_if_cancel_requested(cancel)
                    time.sleep(min(.005, remaining))
            else:
                raise_if_cancel_requested(cancel)
        finally:
            mouse_event(up)
        if i + 1 < count:
            sleep_with_cancel(0.08, cancel)


def drag(start, end, duration_ms, cancel, guard):
    duration = integer(duration_ms, 'duration_ms', 50) / 1000
    raise_if_cancel_requested(cancel)
    guard(start)
    guard(end)
    move_cursor(start)
    verify_cursor(start, guard)
    raise_if_cancel_requested(cancel)
    mouse_event(2)
    try:
        _path(start, end, duration, cancel, guard)
    finally:
        mouse_event(4)
