"""Physical control context for one observation or action session.

The caller owns the existing low-level monitor and forwards only non-injected
events. Native focus is checked at each callback; UIA is checked at arm/frame
boundaries and never on the hook thread. A custom-drawn text field that exposes
neither native focus/caret nor UIA metadata cannot be detected by these checks.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import math
import os
import threading

from src.runtime_cancellation import CancellationRequested
from . import windows_uia
from .contracts import ComputerUseError, PatternUnavailable, integer
from .windows_state import GUITHREADINFO


POINTER_MOTION = -1  # Internal event, not a virtual key.
CONTROL_KEYS = {0x57: 'w', 0x41: 'a', 0x53: 's', 0x44: 'd', 0x20: 'space',
                0x51: 'q', 0x45: 'e', 0x52: 'r', 0x46: 'f', 0x43: 'c', 0x56: 'v', 0x09: 'tab',
                0x31: '1', 0x32: '2', 0x33: '3', 0x34: '4',
                0x25: 'left', 0x26: 'up', 0x27: 'right', 0x28: 'down',
                0xA0: 'shift_l', 0xA1: 'shift_r', 0xA2: 'ctrl_l', 0xA3: 'ctrl_r'}
_BUTTONS = {0x01: 'mouse_left', 0x02: 'mouse_right', 0x04: 'mouse_middle'}
_CONTROL_ORDER = (*CONTROL_KEYS.values(), *_BUTTONS.values())
_QUEUE_LIMIT = 32
_GUI_MODAL_FLAGS = 0x1E  # Move/size and menu modes.
_UIA_SURFACE_TYPES = frozenset({50000, 50002, 50007, 50008, 50013, 50018, 50019, 50025, 50032, 50033})


def _load_user32():
    api = ctypes.WinDLL('user32', use_last_error=True)
    for name, result, args in (
        ('GetForegroundWindow', wintypes.HWND, ()),
        ('GetWindowThreadProcessId', wintypes.DWORD, (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))),
        ('GetGUIThreadInfo', wintypes.BOOL, (wintypes.DWORD, ctypes.POINTER(GUITHREADINFO))),
        ('IsWindowEnabled', wintypes.BOOL, (wintypes.HWND,)),
        ('WindowFromPhysicalPoint', wintypes.HWND, (wintypes.POINT,)),
        ('SetThreadDpiAwarenessContext', ctypes.c_void_p, (ctypes.c_void_p,)),
        ('ScreenToClient', wintypes.BOOL, (wintypes.HWND, ctypes.POINTER(wintypes.POINT))),
        ('GetClientRect', wintypes.BOOL, (wintypes.HWND, ctypes.POINTER(wintypes.RECT))),
    ):
        function = getattr(api, name)
        function.restype, function.argtypes = result, args
    return api


class _NativeTarget:
    """Local Win32 state only: no cross-process messages, UIA, or key polling."""

    def __init__(self, hwnd: int, pid: int, thread_id: int | None):
        self._api = _load_user32()
        self._hwnd, self._pid, self._thread_id = hwnd, pid, thread_id

    def focused(self) -> bool:
        api, hwnd = self._api, self._hwnd
        if api.GetForegroundWindow() != hwnd or not api.IsWindowEnabled(hwnd):
            return False
        pid = wintypes.DWORD()
        tid = api.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not tid or pid.value != self._pid or self._thread_id not in (None, tid):
            return False
        info = GUITHREADINFO(cbSize=ctypes.sizeof(GUITHREADINFO))
        return (
            bool(api.GetGUIThreadInfo(tid, ctypes.byref(info)))
            and info.hwndActive == hwnd and info.hwndFocus == hwnd
            and info.hwndCapture in (None, hwnd)
            and not (info.flags & _GUI_MODAL_FLAGS or info.hwndMenuOwner
                     or info.hwndMoveSize or info.hwndCaret)
            and api.GetForegroundWindow() == hwnd
        )

    def contains(self, point: tuple[int, int]) -> bool:
        api, hwnd = self._api, self._hwnd
        pos = wintypes.POINT(*point)
        if api.WindowFromPhysicalPoint(pos) != hwnd:
            return False
        # Hook coordinates are physical pixels. Test the client bounds in that
        # same coordinate space, not a DPI-virtualized window/frame rectangle.
        previous = api.SetThreadDpiAwarenessContext(-4)  # Per-monitor aware v2.
        if not previous:
            return False
        try:
            bounds = wintypes.RECT()
            return (bool(api.ScreenToClient(hwnd, ctypes.byref(pos)))
                    and bool(api.GetClientRect(hwnd, ctypes.byref(bounds)))
                    and bounds.left <= pos.x < bounds.right and bounds.top <= pos.y < bounds.bottom)
        finally:
            api.SetThreadDpiAwarenessContext(previous)


def _uia_is_control_surface(client, hwnd: int, pid: int) -> bool:
    # Execute entirely on the existing UIA worker. Do not fetch names, values,
    # selected text, or the accessibility tree to decide whether focus is safe.
    focus = client.focused()
    if (focus is None or focus.CurrentIsPassword or not focus.CurrentHasKeyboardFocus
            or not focus.CurrentIsEnabled or focus.CurrentProcessId != pid
            or focus.CurrentNativeWindowHandle != hwnd
            or focus.CurrentControlType not in _UIA_SURFACE_TYPES):
        return False
    runtime_id = client.runtime_id(focus)
    if runtime_id is None or runtime_id != client.runtime_id(client.window(hwnd)):
        return False
    for pattern in ('Value', 'Text', 'TextEdit'):
        try:
            client.pattern(focus, pattern)
        except PatternUnavailable:
            continue
        return False
    return True


@dataclass(frozen=True, slots=True)
class _Transition:
    control: str
    down: bool | None
    at: float

    def apply(self, held: set[str]) -> None:
        if self.down is None:
            return
        if self.down:
            held.add(self.control)
        else:
            held.discard(self.control)


def _unavailable(reason: str) -> dict:
    return {'source': 'player', 'available': False, 'reason': reason, 'held': [], 'events': []}


class PlayerControls:
    """Consume frame-local transitions, with times relative to the watch origin.

    Before ``arm()`` and after terminal ``close()``, callbacks are inert. The
    hook thread calls ``on_control`` in timestamp order. ``snapshot`` drains
    events at or before its monotonic cutoff, leaving newer events for the next
    frame. No physical key state is polled; pre-existing holds are normally
    unknown until a new down arrives (which can be a keyboard auto-repeat).
    """

    def __init__(self, window: dict, *, verified_root: tuple[int, ...] | None = None):
        self._verified_root = verified_root
        self._probe_owner = object()
        self._hwnd = integer(window.get('id'), 'window.id', 1)
        self._pid = integer(window.get('pid'), 'window.pid', 1)
        thread_id = window.get('thread_id')
        self._thread_id = None if thread_id is None else integer(thread_id, 'window.thread_id', 1)
        self._sample_lock = threading.Lock()
        self._lock = threading.Lock()
        self._native: _NativeTarget | None = None
        self._armed = self._closed = self._authorized = False
        self._focus_epoch = 0
        self._live_held: set[str] = set()
        self._activity = 0
        # Suppression bits only: a key seen down outside authorization must
        # be released before a repeat can be accepted as a fresh press.
        self._blocked: set[str] = set()
        self._base_held: set[str] = set()
        self._pending: deque[_Transition] = deque()
        self._overflow_at: float | None = None
        self._motion_pending = False
        self._last_cutoff = -math.inf

    def shared_state(self) -> tuple[int, frozenset[str]]:
        """Non-consuming physical state for the current verified play session."""
        with self._lock:
            return self._activity, frozenset(self._live_held) if self._authorized else frozenset()

    def _invalidate(self) -> None:
        self._focus_epoch += 1
        self._probe_owner = object()
        self._authorized = False
        self._blocked.update(self._live_held.intersection(CONTROL_KEYS.values()))
        self._live_held.clear()
        self._base_held.clear()
        self._pending.clear()
        self._motion_pending = False
        self._overflow_at = None

    def _check_focus(self, native: _NativeTarget) -> str | None:
        if not native.focused():
            return 'native_focus'
        try:
            runtime = windows_uia._get_runtime()
            if self._verified_root is not None:
                owner = self._probe_owner
                safe = runtime.call(lambda client: client.control_surface(
                    self._hwnd, self._pid, self._verified_root, _UIA_SURFACE_TYPES, owner), timeout=.25)
            else:
                safe = runtime.call(lambda client: _uia_is_control_surface(client, self._hwnd, self._pid))
        except CancellationRequested:
            raise
        except TimeoutError:
            return 'uia_timeout'
        except (ComputerUseError, ImportError, OSError, RuntimeError):
            return 'uia_unavailable'
        if not safe:
            return 'uia_focus'
        return None if native.focused() else 'native_focus'

    def arm(self) -> None:
        """Start evaluating the selected window without installing another hook."""
        with self._sample_lock:
            with self._lock:
                if self._closed or self._armed:
                    return
            native = None
            if os.name == 'nt':
                try:
                    native = _NativeTarget(self._hwnd, self._pid, self._thread_id)
                except (AttributeError, OSError):
                    # Unsupported desktop API: report native_unavailable, never bypass it.
                    pass
            with self._lock:
                if self._closed:
                    return
                self._armed, self._native = True, native
                epoch = self._focus_epoch
            if native is not None:
                reason = self._check_focus(native)
                with self._lock:
                    if not self._closed and epoch == self._focus_epoch:
                        self._authorized = reason is None

    def on_control(self, vk: int, down: bool, now: float, point: tuple[int, int] | None = None) -> bool:
        """Forward one physical hook transition. Coordinates are used only for hit-testing."""
        control = CONTROL_KEYS.get(vk) if point is None else _BUTTONS.get(vk)
        motion = vk == POINTER_MOTION and point is not None
        if motion:
            control = 'mouse_move'
        if control is None:
            return False
        with self._lock:
            native = self._native
            if native is None or (motion and (self._motion_pending or not self._authorized)):
                return False
            if not native.focused():
                self._invalidate()
            elif point is not None and not native.contains(point):
                if motion:
                    return False  # Hovering over another window does not release keyboard holds.
                self._invalidate()
            if point is None:
                if not down:
                    self._blocked.discard(control)
                elif not self._authorized:
                    self._blocked.add(control)
            if not self._authorized or control in self._blocked or (not motion and down == (control in self._live_held)):
                return False
            if motion:
                self._motion_pending = True
            event = _Transition(control, None if motion else down, now)
            self._activity += 1
            event.apply(self._live_held)
            if len(self._pending) == _QUEUE_LIMIT:
                discarded = self._pending.popleft()
                if discarded.down is None:
                    self._motion_pending = False
                discarded.apply(self._base_held)
                self._overflow_at = discarded.at
            self._pending.append(event)
            return True

    def snapshot(self, origin: float, cutoff: float | Callable[[], float]) -> dict:
        """For a live sample take the joint journal cutoff after verifying focus."""
        with self._sample_lock:
            with self._lock:
                if self._closed:
                    return _unavailable('closed')
                if not self._armed:
                    return _unavailable('not_armed')
                native = self._native
                if native is None:
                    return _unavailable('native_unavailable')
                epoch = self._focus_epoch
            reason = self._check_focus(native)
            with self._lock:
                if self._closed:
                    return _unavailable('closed')
                if reason is not None:
                    self._invalidate()
                    return _unavailable(reason)
                if epoch != self._focus_epoch:
                    return _unavailable('focus_changed')
                if callable(cutoff):
                    cutoff = cutoff()
                if not math.isfinite(origin) or not math.isfinite(cutoff) or origin > cutoff:
                    raise ValueError('Expected finite monotonic origin <= cutoff.')
                if cutoff < self._last_cutoff:
                    raise ValueError('Player control snapshot cutoffs must be nondecreasing.')
                self._last_cutoff = cutoff
                self._authorized = True
                return self._drain(origin, cutoff)

    def _drain(self, origin: float, cutoff: float) -> dict:
        if self._overflow_at is not None and self._overflow_at > cutoff:
            return _unavailable('queue_overflow')  # Held state at this cutoff cannot be reconstructed.
        events = []
        while self._pending and self._pending[0].at <= cutoff:
            event = self._pending.popleft()
            event.apply(self._base_held)
            if event.down is None:
                self._motion_pending = False
            if event.at >= origin:
                item = dict(source='player', control=event.control, at_ms=round((event.at - origin) * 1000))
                if event.down is not None:
                    item['down'] = event.down
                events.append(item)
        result = {'source': 'player', 'available': True, 'events': events,
                  'held': [control for control in _CONTROL_ORDER if control in self._base_held]}
        if self._overflow_at is not None:
            result['truncated'] = True
            self._overflow_at = None
        return result

    def close(self) -> None:
        """Stop accepting input immediately, even during an in-flight UIA check."""
        with self._lock:
            self._closed = True
            self._native = None
            self._invalidate()
            self._blocked.clear()


class ControlTimeline:
    """One image stream, independent control sources. Never retarget the screenshot on focus changes."""

    def __init__(self, windows, backend):
        self.sources = [(window, PlayerControls(window)) for window in windows]
        self.backend = backend
        self.previous = None
        self.changed = threading.Event()

    def arm(self):
        for _, source in self.sources:
            source.arm()

    def on_control(self, vk, down, now, point=None):
        for _, source in self.sources:
            if source.on_control(vk, down, now, point):
                self.changed.set()

    def snapshot(self, origin, cutoff):
        self.changed.clear()
        active = None
        for window, source in self.sources:
            context = source.snapshot(origin, cutoff)
            if context['available'] or context.get('reason') != 'native_focus':
                current = self.backend.resolve(window)
                if current['is_foreground']:
                    active = dict(context, window_id=window['id'])
        if active is None:
            active = dict(_unavailable('outside_scope_or_focus'), window_id=None)
        active['focus_changed'] = active['window_id'] != self.previous
        self.previous = active['window_id']
        return active

    def close(self):
        for _, source in self.sources:
            source.close()
