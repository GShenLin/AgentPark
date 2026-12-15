from types import SimpleNamespace
import threading

import pytest

from src.computer_use import player_controls as mod
from src.runtime_cancellation import CancellationRequested


W, A, S, D, SPACE = 0x57, 0x41, 0x53, 0x44, 0x20
LEFT, RIGHT, MIDDLE = 0x01, 0x02, 0x04
HWND, PID, TID = 0x1234, 7, 8
WINDOW = {'id': HWND, 'pid': PID, 'thread_id': TID}
POINT = (-190, 49)


class Native:
    """Entirely synthetic Win32 calls, including screen-to-client conversion."""

    def __init__(self):
        self.foreground = HWND
        self.pid = PID
        self.tid = TID
        self.enabled = True
        self.gui_ok = True
        self.active = self.focus = HWND
        self.capture = self.menu = self.move = self.caret = None
        self.flags = 0
        self.hit = HWND
        self.dpi = -2
        self.convert = True
        self.native_reads = 0

    def GetForegroundWindow(self):
        self.native_reads += 1
        return self.foreground

    def IsWindowEnabled(self, hwnd):
        assert hwnd == HWND
        return self.enabled

    def GetWindowThreadProcessId(self, hwnd, pid):
        assert hwnd == HWND
        pid._obj.value = self.pid
        return self.tid

    def GetGUIThreadInfo(self, tid, info):
        assert tid == self.tid
        info = info._obj
        info.hwndActive, info.hwndFocus = self.active, self.focus
        info.hwndCapture, info.hwndMenuOwner = self.capture, self.menu
        info.hwndMoveSize, info.hwndCaret, info.flags = self.move, self.caret, self.flags
        return self.gui_ok

    def WindowFromPhysicalPoint(self, point):
        return self.hit

    def SetThreadDpiAwarenessContext(self, dpi):
        previous, self.dpi = self.dpi, dpi
        return previous

    def ScreenToClient(self, hwnd, point):
        assert hwnd == HWND and self.dpi == -4
        point._obj.x += 200
        point._obj.y -= 45
        return self.convert

    def GetClientRect(self, hwnd, rect):
        assert hwnd == HWND and self.dpi == -4
        rect._obj.right = rect._obj.bottom = 100
        return True


class UIA:
    def __init__(self):
        self.root = self.focus = SimpleNamespace(
            CurrentIsPassword=False, CurrentHasKeyboardFocus=True, CurrentIsEnabled=True,
            CurrentProcessId=PID, CurrentNativeWindowHandle=HWND, CurrentControlType=50033, rid=[1, 2],
        )
        self.patterns = set()
        self.calls = 0

    def call(self, operation):
        self.calls += 1
        return operation(self)

    def focused(self):
        return self.focus

    def window(self, hwnd):
        assert hwnd == HWND
        return self.root

    def runtime_id(self, element):
        return element.rid

    def pattern(self, element, name):
        assert element is self.focus
        if name not in self.patterns:
            raise mod.PatternUnavailable(name)
        return object()


@pytest.fixture
def setup(monkeypatch):
    native, uia = Native(), UIA()
    monkeypatch.setattr(mod, 'os', SimpleNamespace(name='nt'))
    monkeypatch.setattr(mod, '_load_user32', lambda: native)
    monkeypatch.setattr(mod.windows_uia, '_get_runtime', lambda: uia)
    return mod.PlayerControls(WINDOW), native, uia


def event(control, down, at_ms):
    return {'source': 'player', 'control': control, 'down': down, 'at_ms': at_ms}


def unavailable(reason):
    return {'source': 'player', 'available': False, 'reason': reason, 'held': [], 'events': []}


def test_session_allowlist_no_uia_on_hook_and_terminal_close(setup):
    controls, native, uia = setup
    controls.on_control(W, True, 10)
    assert controls.snapshot(10, 10) == unavailable('not_armed')
    assert native.native_reads == uia.calls == 0
    controls.arm()
    controls.arm()
    assert uia.calls == 1

    native_reads = native.native_reads
    for vk, point in [(0x45, None), (0x1B, None), (0x05, POINT), (W, POINT), (LEFT, None)]:
        controls.on_control(vk, True, 10, point)
    assert native.native_reads == native_reads
    for vk, point in [(W, None), (A, None), (S, None), (D, None), (SPACE, None),
                      (LEFT, POINT), (RIGHT, POINT), (MIDDLE, POINT)]:
        controls.on_control(vk, True, 10.1, point)
        controls.on_control(vk, True, 10.2, point)
    assert uia.calls == 1
    names = ['w', 'a', 's', 'd', 'space', 'mouse_left', 'mouse_right', 'mouse_middle']
    assert controls.snapshot(10, 10.25) == {
        'source': 'player', 'available': True, 'held': names,
        'events': [event(name, True, 100) for name in names],
    }
    controls.close()
    controls.close()
    controls.arm()
    controls.on_control(W, True, 11)
    assert controls.snapshot(10, 11) == unavailable('closed')
    assert uia.calls == 2


def test_short_clicks_origin_and_cutoff_partition(setup):
    controls, _, _ = setup
    controls.arm()
    controls.on_control(W, True, 9.9)
    controls.on_control(LEFT, True, 10.1, POINT)
    controls.on_control(LEFT, False, 10.101, POINT)
    controls.on_control(W, False, 10.2)
    controls.on_control(W, False, 10.21)
    first = controls.snapshot(10, 10.101)
    assert first['held'] == ['w']
    assert first['events'] == [event('mouse_left', True, 100), event('mouse_left', False, 101)]
    second = controls.snapshot(10, 10.2)
    assert second['held'] == []
    assert second['events'] == [event('w', False, 200)]
    assert controls.snapshot(10, 10.2)['events'] == []


def test_multiwindow_context_keeps_one_clock_without_cross_attribution(monkeypatch):
    active = 10
    windows = [dict(id=10), dict(id=11)]

    class Source:
        def __init__(self, window):
            self.id = window['id']
            self.events = []

        def on_control(self, vk, down, now, point):
            if active == self.id:
                self.events.append((vk, down, now))
                return True
            return False

        def snapshot(self, origin, cutoff):
            if self.id != active:
                return unavailable('native_focus')
            events, self.events = self.events, []
            return dict(available=True, source='player', held=[], events=[
                event(mod.CONTROL_KEYS[vk], down, round(1000*(at-origin))) for vk, down, at in events])

    monkeypatch.setattr(mod, 'PlayerControls', Source)
    backend = SimpleNamespace(resolve=lambda w: dict(w, is_foreground=w['id'] == active))
    controls = mod.ControlTimeline(windows, backend)
    controls.on_control(W, True, 10.1)
    assert controls.changed.is_set()
    first = controls.snapshot(10, 10.2)
    assert first['window_id'] == 10 and first['events'] == [event('w', True, 100)]
    active = 11
    controls.on_control(SPACE, True, 10.3)
    second = controls.snapshot(10, 10.4)
    assert second['window_id'] == 11 and second['focus_changed']
    assert second['events'] == [event('space', True, 300)]
    active = 99
    controls.on_control(D, True, 10.5)
    assert not controls.changed.is_set()
    outside = controls.snapshot(10, 10.6)
    assert outside['window_id'] is None and outside['events'] == []
    active = 10
    assert controls.snapshot(10, 10.7)['focus_changed']


@pytest.mark.parametrize(('field', 'bad'), [
    ('foreground', 2), ('pid', 2), ('tid', 2), ('enabled', False), ('gui_ok', False),
    ('active', 2), ('focus', 2), ('focus', None), ('menu', HWND), ('flags', 4),
    ('flags', 8), ('flags', 16), ('flags', 2), ('move', HWND), ('caret', HWND), ('capture', 2),
])
def test_native_rejection_invalidates_even_if_focus_returns_before_frame(setup, field, bad):
    controls, native, _ = setup
    controls.arm()
    controls.on_control(A, True, 10.1)
    previous = getattr(native, field)
    setattr(native, field, bad)
    controls.on_control(W, True, 10.2)
    setattr(native, field, previous)
    assert controls.snapshot(10, 10.3)['events'] == []
    controls.on_control(W, True, 10.4)  # Auto-repeat from an unauthorized focus.
    controls.on_control(A, True, 10.4)  # Previously held control was cleared and suppressed.
    assert controls.snapshot(10, 10.5)['held'] == []
    controls.on_control(W, False, 10.6)
    controls.on_control(W, True, 10.7)
    assert controls.snapshot(10, 10.8)['events'] == [event('w', True, 700)]


@pytest.mark.parametrize(('field', 'bad', 'point'), [
    ('hit', 2, POINT), ('hit', None, POINT), ('convert', False, POINT),
    ('hit', HWND, (-201, 49)), ('hit', HWND, (-100, 49)), ('hit', HWND, (-190, 45+100)),
])
def test_mouse_requires_exact_physical_window_and_client_area(setup, field, bad, point):
    controls, native, _ = setup
    controls.arm()
    setattr(native, field, bad)
    controls.on_control(LEFT, True, 10.1, point)
    assert native.dpi == -2
    assert controls.snapshot(10, 10.2)['events'] == []


def test_outside_release_does_not_leave_a_held_button(setup):
    controls, native, _ = setup
    controls.arm()
    native.capture = HWND
    controls.on_control(RIGHT, True, 10.1, POINT)
    assert controls.snapshot(10, 10.2)['held'] == ['mouse_right']
    native.hit = 2
    controls.on_control(RIGHT, False, 10.3, POINT)
    assert controls.snapshot(10, 10.4)['held'] == []


@pytest.mark.parametrize(('prop', 'value'), [
    ('CurrentIsPassword', True), ('CurrentControlType', 50004), ('CurrentControlType', 50030),
    ('CurrentControlType', 50009), ('CurrentHasKeyboardFocus', False), ('CurrentIsEnabled', False),
    ('CurrentProcessId', 2), ('CurrentNativeWindowHandle', 0), ('rid', [1, 3]), ('rid', None),
    ('focus', None), ('patterns', {'Value'}), ('patterns', {'Text'}), ('patterns', {'TextEdit'}),
])
def test_uia_rejects_text_password_other_focus_and_clears_pending(setup, prop, value):
    controls, _, uia = setup
    controls.arm()
    controls.on_control(D, True, 10.1)
    if prop in ('focus', 'patterns'):
        setattr(uia, prop, value)
    else:
        uia.focus = SimpleNamespace(**{**vars(uia.root), prop: value})
    assert controls.snapshot(10, 10.2) == unavailable('uia_focus')
    uia.focus, uia.patterns = uia.root, set()
    assert controls.snapshot(10, 10.3)['events'] == []


def test_unsafe_at_arm_and_fail_closed_on_uia_error(setup, monkeypatch):
    controls, _, uia = setup
    uia.focus = None
    controls.arm()
    controls.on_control(W, True, 10.1)
    uia.focus = uia.root
    assert controls.snapshot(10, 10.2)['held'] == []
    controls.on_control(A, True, 10.3)
    with monkeypatch.context() as scoped:
        def unavailable_call(operation):
            raise RuntimeError('synthetic provider failure')
        scoped.setattr(uia, 'call', unavailable_call)
        assert controls.snapshot(10, 10.4) == unavailable('uia_unavailable')
    assert controls.snapshot(10, 10.5)['events'] == []


def test_platform_unavailable_and_cancellation_propagates(setup, monkeypatch):
    controls, _, uia = setup
    with monkeypatch.context() as scoped:
        scoped.setattr(mod, 'os', SimpleNamespace(name='posix'))
        assert mod.PlayerControls(WINDOW).snapshot(10, 10) == unavailable('not_armed')
        other = mod.PlayerControls(WINDOW)
        other.arm()
        assert other.snapshot(10, 10) == unavailable('native_unavailable')
    controls.arm()

    def cancelled(operation):
        raise CancellationRequested('test cancellation')

    monkeypatch.setattr(uia, 'call', cancelled)
    with pytest.raises(CancellationRequested, match='test cancellation'):
        controls.snapshot(10, 10)


def test_queue_limit_and_held_after_discarding_old_edge(setup, monkeypatch):
    controls, _, _ = setup
    monkeypatch.setattr(mod, '_QUEUE_LIMIT', 2)
    controls.arm()
    controls.on_control(W, True, 10.1)
    controls.on_control(LEFT, True, 10.2, POINT)
    controls.on_control(LEFT, False, 10.3, POINT)
    assert controls.snapshot(10, 10.05) == unavailable('queue_overflow')
    result = controls.snapshot(10, 10.3)
    assert result == {'source': 'player', 'available': True, 'truncated': True,
                      'held': ['w'], 'events': [event('mouse_left', True, 200), event('mouse_left', False, 300)]}
    assert 'truncated' not in controls.snapshot(10, 10.4)


@pytest.mark.parametrize('change', ['event', 'focus_loss', 'close'])
def test_hook_and_close_can_run_while_snapshot_waits_for_uia(setup, monkeypatch, change):
    controls, native, uia = setup
    controls.arm()
    controls.on_control(SPACE, True, 10.1)
    started, release = threading.Event(), threading.Event()
    original_call = uia.call

    def slow_call(operation):
        assert threading.current_thread() is worker
        started.set()
        assert release.wait(2)
        return original_call(operation)

    monkeypatch.setattr(uia, 'call', slow_call)
    results = []
    worker = threading.Thread(target=lambda: results.append(controls.snapshot(10, 10.2)))
    worker.start()
    try:
        assert started.wait(2)
        if change == 'event':
            controls.on_control(SPACE, False, 10.3)
        elif change == 'close':
            controls.close()
        else:
            native.foreground = 2
            controls.on_control(SPACE, False, 10.15)
            native.foreground = HWND
    finally:
        release.set()
        worker.join(2)
    assert not worker.is_alive()
    if change == 'event':
        assert results[0]['held'] == ['space']
        assert results[0]['events'] == [event('space', True, 100)]
        monkeypatch.setattr(uia, 'call', original_call)
        assert controls.snapshot(10, 10.3)['events'] == [event('space', False, 300)]
    else:
        assert results == [unavailable('closed' if change == 'close' else 'focus_changed')]
