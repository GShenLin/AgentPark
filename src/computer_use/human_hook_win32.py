"""Win32 WH_KEYBOARD_LL / WH_MOUSE_LL monitor for explicit Esc overrides and shared player edges."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import threading
import time
from typing import Callable

from .player_controls import CONTROL_KEYS, POINTER_MOTION

_WH_KEYBOARD_LL = 13
_WH_MOUSE_LL = 14
_WM_KEYDOWN = 0x0100
_WM_SYSKEYDOWN = 0x0104
_KEY_EDGES = {_WM_KEYDOWN: True, _WM_SYSKEYDOWN: True, 0x0101: False, 0x0105: False}
_BUTTON_EDGES = {
    0x0201: (1, True), 0x0202: (1, False),
    0x0204: (2, True), 0x0205: (2, False),
    0x0207: (4, True), 0x0208: (4, False),
}
_WM_MOUSEMOVE = 0x0200
_WM_QUIT = 0x0012
_LLKHF_INJECTED = 0x10
_LLMHF_INJECTED = 0x01
ULONG_PTR = ctypes.c_size_t
LRESULT = ctypes.c_ssize_t


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ('vkCode', wintypes.DWORD),
        ('scanCode', wintypes.DWORD),
        ('flags', wintypes.DWORD),
        ('time', wintypes.DWORD),
        ('dwExtraInfo', ULONG_PTR),
    ]


class _MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ('pt', wintypes.POINT),
        ('mouseData', wintypes.DWORD),
        ('flags', wintypes.DWORD),
        ('time', wintypes.DWORD),
        ('dwExtraInfo', ULONG_PTR),
    ]


class Win32LowLevelInputMonitor:
    """Short-lived Win32 WH_KEYBOARD_LL / WH_MOUSE_LL monitor active only during automation."""

    def __init__(
        self,
        detector,
        *,
        player_edge: Callable[[int, bool, float, tuple[int, int] | None], None] | None = None,
    ) -> None:
        self.detector = detector
        self.player_edge = player_edge
        self._installed = False
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._ready = threading.Event()
        self._stop_requested = threading.Event()

    def start(self) -> bool:
        if os.name != 'nt':
            return False
        self._stop_requested.clear()
        self._ready.clear()
        self._thread = threading.Thread(
            target=self._run, name='computer-use-human-guard', daemon=True,
        )
        self._thread.start()
        return self._ready.wait(timeout=1.0) and self._installed

    def stop(self) -> None:
        self._stop_requested.set()
        tid = self._thread_id
        if os.name == 'nt' and tid is not None:
            try:
                user32 = ctypes.WinDLL('user32', use_last_error=True)
                user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
                user32.PostThreadMessageW.restype = wintypes.BOOL
                user32.PostThreadMessageW(tid, _WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._thread = None
        self._thread_id = None

    def _player_input(self, vk, down, injected, point=None):
        receiver = self.player_edge
        if injected or receiver is None or self.detector.token.is_triggered:
            return
        try:
            receiver(vk, down, time.perf_counter(), point)
        except Exception as exc:
            self.detector.token.trigger('guard_failed', f'Control monitor failed: {exc}')

    def _run(self) -> None:
        user32 = ctypes.WinDLL('user32', use_last_error=True)
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        hook_proc_type = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, hook_proc_type, wintypes.HINSTANCE, wintypes.DWORD]
        user32.SetWindowsHookExW.restype = wintypes.HANDLE
        user32.CallNextHookEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        user32.CallNextHookEx.restype = LRESULT
        user32.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
        user32.UnhookWindowsHookEx.restype = wintypes.BOOL
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.restype = wintypes.BOOL
        user32.PeekMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT,
        ]
        user32.PeekMessageW.restype = wintypes.BOOL
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        @hook_proc_type
        def on_keyboard(n_code, w_param, l_param):
            if n_code == 0 and w_param in _KEY_EDGES:
                info = ctypes.cast(l_param, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                injected = bool(info.flags & _LLKHF_INJECTED)
                if _KEY_EDGES[w_param]:
                    self.detector.on_key_down(int(info.vkCode), int(info.dwExtraInfo), injected, time.perf_counter())
                if info.vkCode in CONTROL_KEYS:
                    self._player_input(info.vkCode, _KEY_EDGES[w_param], injected)
            return user32.CallNextHookEx(None, n_code, w_param, l_param)

        @hook_proc_type
        def on_mouse(n_code, w_param, l_param):
            if n_code == 0:
                info = ctypes.cast(l_param, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                injected = bool(info.flags & _LLMHF_INJECTED)
                if w_param in _BUTTON_EDGES:
                    self._player_input(*_BUTTON_EDGES[w_param], injected, (info.pt.x, info.pt.y))
                elif w_param == _WM_MOUSEMOVE:
                    self._player_input(POINTER_MOTION, True, injected, (info.pt.x, info.pt.y))
            return user32.CallNextHookEx(None, n_code, w_param, l_param)

        self._thread_id = int(kernel32.GetCurrentThreadId())
        # Force thread message-queue creation before signalling ready so PostThreadMessageW(WM_QUIT) never drops.
        init_msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(init_msg), None, 0, 0, 0)
        kb_hook = user32.SetWindowsHookExW(_WH_KEYBOARD_LL, on_keyboard, None, 0)
        ms_hook = user32.SetWindowsHookExW(_WH_MOUSE_LL, on_mouse, None, 0)
        self._installed = bool(kb_hook and ms_hook)
        self._ready.set()
        try:
            if not self._installed:
                return
            msg = wintypes.MSG()
            while not self._stop_requested.is_set():
                res = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if res <= 0:
                    break
        finally:
            if not self._stop_requested.is_set():
                self.detector.token.trigger('guard_failed', 'Desktop input monitor unavailable.')
            if kb_hook:
                user32.UnhookWindowsHookEx(kb_hook)
            if ms_hook:
                user32.UnhookWindowsHookEx(ms_hook)
