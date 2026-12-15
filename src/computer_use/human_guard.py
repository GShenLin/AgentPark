"""Hardware-level emergency stop (double-Esc) and human mouse-override detection."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import math
import os
import threading
import time
from typing import Any

from src.runtime_cancellation import (
    CancellationRequested,
    CancellationSignal,
    CombinedCancellationSource,
)
from .windows_input import AGENTPARK_INPUT_SIGNATURE

GUARD_ERROR_REASONS = frozenset({'guard_failed', 'hud_closed'})

_WH_KEYBOARD_LL = 13
_WH_MOUSE_LL = 14
_WM_KEYDOWN = 0x0100
_WM_SYSKEYDOWN = 0x0104
_WM_MOUSEMOVE = 0x0200
_WM_LBUTTONDOWN = 0x0201
_WM_RBUTTONDOWN = 0x0204
_WM_MBUTTONDOWN = 0x0207
_WM_QUIT = 0x0012
_VK_ESCAPE = 0x1B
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


class HumanOverrideInterrupt(CancellationRequested):
    """Raised when the human operator takes back control or triggers emergency stop."""

    def __init__(self, reason: str, detail: str = '') -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(detail or f'Desktop automation interrupted by user ({reason}).')


class HumanInterruptToken:
    """Thread-safe interrupt token bridging human overrides into runtime cancellation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._signal = CancellationSignal()
        self._reason: str | None = None
        self._detail: str = ''

    @property
    def signal(self) -> CancellationSignal:
        return self._signal

    @property
    def is_triggered(self) -> bool:
        return self._signal.is_set()

    @property
    def reason(self) -> str | None:
        with self._lock:
            return self._reason

    @property
    def detail(self) -> str:
        with self._lock:
            return self._detail

    def trigger(self, reason: str, detail: str = '') -> bool:
        with self._lock:
            if self._reason is not None:
                return False
            self._reason = reason
            self._detail = detail or f'Interrupted by user ({reason}).'
        self._signal.set()
        return True

    def combine(self, upstream_cancel: Any):
        if upstream_cancel is None:
            return self._signal
        return CombinedCancellationSource((upstream_cancel, self._signal))

    def raise_if_triggered(self) -> None:
        if self.is_triggered:
            raise HumanOverrideInterrupt(self.reason or 'user_interrupt', self.detail)


class HumanOverrideDetector:
    """Deterministic state machine separating signed AgentPark input from human overrides."""

    def __init__(
        self,
        token: HumanInterruptToken,
        *,
        double_escape_window_sec: float = 0.45,
        mouse_distance_threshold_px: float = 64.0,
        input_signature: int = AGENTPARK_INPUT_SIGNATURE,
    ) -> None:
        self.token = token
        self.double_escape_window_sec = double_escape_window_sec
        self.mouse_distance_threshold_px = mouse_distance_threshold_px
        self.input_signature = input_signature
        self._last_escape_at: float | None = None
        self._mouse_anchor: tuple[int, int] | None = None

    def is_agent_input(self, extra_info: int, injected: bool) -> bool:
        return injected and (extra_info & 0xFFFFFFFF) == self.input_signature

    def on_key_down(self, vk_code: int, extra_info: int, injected: bool, now: float) -> bool:
        if self.is_agent_input(extra_info, injected):
            return False
        if vk_code != _VK_ESCAPE:
            return False
        if self._last_escape_at is not None and (now - self._last_escape_at) <= self.double_escape_window_sec:
            self._last_escape_at = None
            return self.token.trigger('double_escape', 'User pressed Escape twice to stop desktop control.')
        self._last_escape_at = now
        return False

    def on_mouse_move(self, x: int, y: int, extra_info: int, injected: bool) -> bool:
        if self.is_agent_input(extra_info, injected):
            # Re-anchor to AgentPark's legitimate cursor move so subsequent human movement is measured cleanly.
            self._mouse_anchor = (x, y)
            return False
        if self._mouse_anchor is None:
            self._mouse_anchor = (x, y)
            return False
        distance = math.hypot(x - self._mouse_anchor[0], y - self._mouse_anchor[1])
        if distance >= self.mouse_distance_threshold_px:
            return self.token.trigger(
                'human_mouse_override',
                f'User moved mouse {round(distance)}px to take back desktop control.',
            )
        return False

    def on_mouse_button(self, extra_info: int, injected: bool) -> bool:
        if self.is_agent_input(extra_info, injected):
            return False
        return self.token.trigger('human_mouse_override', 'User clicked mouse to take back desktop control.')


class Win32LowLevelInputMonitor:
    """Short-lived Win32 WH_KEYBOARD_LL / WH_MOUSE_LL monitor active only during automation."""

    def __init__(self, detector: HumanOverrideDetector, *, keyboard_only: bool = False) -> None:
        self.detector = detector
        self.keyboard_only = keyboard_only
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
            if n_code == 0 and w_param in (_WM_KEYDOWN, _WM_SYSKEYDOWN):
                info = ctypes.cast(l_param, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                self.detector.on_key_down(
                    int(info.vkCode), int(info.dwExtraInfo), bool(info.flags & _LLKHF_INJECTED), time.monotonic(),
                )
            return user32.CallNextHookEx(None, n_code, w_param, l_param)

        @hook_proc_type
        def on_mouse(n_code, w_param, l_param):
            if n_code == 0:
                info = ctypes.cast(l_param, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                injected = bool(info.flags & _LLMHF_INJECTED)
                if w_param == _WM_MOUSEMOVE:
                    self.detector.on_mouse_move(int(info.pt.x), int(info.pt.y), int(info.dwExtraInfo), injected)
                elif w_param in (_WM_LBUTTONDOWN, _WM_RBUTTONDOWN, _WM_MBUTTONDOWN):
                    self.detector.on_mouse_button(int(info.dwExtraInfo), injected)
            return user32.CallNextHookEx(None, n_code, w_param, l_param)

        self._thread_id = int(kernel32.GetCurrentThreadId())
        # Force thread message-queue creation before signalling ready so PostThreadMessageW(WM_QUIT) never drops.
        init_msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(init_msg), None, 0, 0, 0)
        kb_hook = user32.SetWindowsHookExW(_WH_KEYBOARD_LL, on_keyboard, None, 0)
        ms_hook = None if self.keyboard_only else user32.SetWindowsHookExW(_WH_MOUSE_LL, on_mouse, None, 0)
        self._installed = bool(kb_hook and (self.keyboard_only or ms_hook))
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


class HumanInputGuard:
    """Scoped desktop protection: double-Esc stop and human mouse-override."""

    def __init__(
        self,
        *,
        enable_os_hooks: bool = True,
        double_escape_window_sec: float = 0.45,
        mouse_distance_threshold_px: float = 64.0,
    ) -> None:
        self.enable_os_hooks = enable_os_hooks
        self.double_escape_window_sec = double_escape_window_sec
        self.mouse_distance_threshold_px = mouse_distance_threshold_px

    @contextmanager
    def session(self, upstream_cancel: Any = None, *, token: HumanInterruptToken | None = None):
        interrupt_token = token or HumanInterruptToken()
        detector = HumanOverrideDetector(
            interrupt_token,
            double_escape_window_sec=self.double_escape_window_sec,
            mouse_distance_threshold_px=self.mouse_distance_threshold_px,
        )
        monitor = Win32LowLevelInputMonitor(detector) if self.enable_os_hooks else None
        try:
            if monitor is not None and not monitor.start():
                interrupt_token.trigger('guard_failed', 'Cannot install desktop input monitor.')
            interrupt_token.raise_if_triggered()
            yield interrupt_token, interrupt_token.combine(upstream_cancel)
        finally:
            if monitor is not None:
                monitor.stop()
