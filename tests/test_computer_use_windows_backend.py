from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.computer_use import windows_session
from src.computer_use.contracts import ComputerUseError
from src.computer_use.timed_input import compile_timeline, play
from src.computer_use.windows_backend import WindowsBackend


CURRENT_WINDOW = {
    'id': 264198,
    'app': 'process:C:\\UnrealEditor.exe',
    'pid': 23024,
    'process_started': '2026-09-20T06:40:40.558000+00:00',
    'title': 'DemoGame - Unreal Editor',
}


def backend_with_current_window():
    backend = object.__new__(WindowsBackend)
    backend._window = lambda _hwnd: CURRENT_WINDOW.copy()
    return backend


@pytest.fixture
def desktop(monkeypatch):
    user = SimpleNamespace(OpenInputDesktop=Mock(return_value=9), CloseDesktop=Mock(return_value=True))
    monkeypatch.setattr(windows_session, '_desktop_api', lambda: user)
    return user


def test_desktop_access_depends_on_windows_handle_not_session_metadata(desktop):
    WindowsBackend._desktop_available()
    desktop.OpenInputDesktop.assert_called_once_with(0, False, 1)
    desktop.CloseDesktop.assert_called_once_with(9)


def test_desktop_access_is_rechecked_after_error(desktop):
    desktop.OpenInputDesktop.side_effect = [None, 17]
    with pytest.raises(ComputerUseError, match='OpenInputDesktop'):
        WindowsBackend._desktop_available()
    desktop.CloseDesktop.assert_not_called()
    WindowsBackend._desktop_available()
    desktop.CloseDesktop.assert_called_once_with(17)


def test_failed_close_is_reported(desktop):
    desktop.CloseDesktop.return_value = False
    with pytest.raises(ComputerUseError, match='close'):
        WindowsBackend._desktop_available()


def test_lost_desktop_access_during_playback_still_releases_movement(desktop):
    desktop.OpenInputDesktop.side_effect = [9, None]
    edges = []
    device = SimpleNamespace(check=WindowsBackend._desktop_available,
                             key=lambda *edge: edges.append(edge))
    schedule = compile_timeline([dict(action='hold_key', key='w', duration_ms=800),
                                 dict(action='hold_key', key='f', duration_ms=150, at_ms=600)])
    with pytest.raises(ComputerUseError, match='unavailable'):
        play(schedule, device, None, 0, lambda *_: None, clock=lambda: 0.)
    assert edges == [('w', True), ('w', False)]
    desktop.CloseDesktop.assert_called_once_with(9)


@pytest.mark.parametrize('process_started', [
    '2026-09-20T06:40:40.558+00:00',
    '2026-09-20T06:40:40.558000+00:00',
    '2026-09-20T14:40:40.558+08:00',
])
def test_resolve_compares_process_start_as_an_instant(process_started):
    supplied = {**CURRENT_WINDOW, 'process_started': process_started}

    assert backend_with_current_window().resolve(supplied) == CURRENT_WINDOW


@pytest.mark.parametrize('process_started', [None, '', 'not-a-timestamp', '2026-09-20T06:40:40.558'])
def test_resolve_rejects_invalid_process_start_contract(process_started):
    supplied = {**CURRENT_WINDOW, 'process_started': process_started}

    with pytest.raises(ComputerUseError, match='window.process_started must be an ISO-8601 timestamp'):
        backend_with_current_window().resolve(supplied)


def test_resolve_reports_process_start_mismatch_explicitly():
    supplied = {**CURRENT_WINDOW, 'process_started': '2026-09-20T06:40:41.558+00:00'}

    with pytest.raises(ComputerUseError, match='field process_started does not match'):
        backend_with_current_window().resolve(supplied)


def test_resolve_reports_the_mismatched_identity_field():
    supplied = {**CURRENT_WINDOW, 'pid': CURRENT_WINDOW['pid'] + 1}

    with pytest.raises(ComputerUseError, match='field pid does not match'):
        backend_with_current_window().resolve(supplied)


def test_window_discovery_includes_visible_untitled_popups(monkeypatch):
    import sys
    from types import SimpleNamespace
    from functions.computer_use_tools import _WINDOW
    from jsonschema import validate
    monkeypatch.setitem(sys.modules, 'win32gui', SimpleNamespace(
        EnumWindows=lambda callback, arg: [callback(hwnd, arg) for hwnd in (10, 20, 30)],
        IsWindowVisible=lambda hwnd: hwnd != 30))
    monkeypatch.setitem(sys.modules, 'pywintypes', SimpleNamespace(error=OSError))
    backend = object.__new__(WindowsBackend)
    backend._window = lambda hwnd: {**CURRENT_WINDOW, 'id': hwnd,
                                  'title': 'Editor' if hwnd == 10 else '',
                                  'class_name': 'Popup', 'owner_id': 10, 'thread_id': 123,
                                  'is_foreground': hwnd == 10, 'enabled': True,
                                  'no_activate': hwnd == 20, 'is_tool_window': hwnd == 20}
    windows = backend.list_windows()
    assert [w['id'] for w in windows] == [10, 20]
    assert windows[1]['title'] == ''
    for window in windows:
        validate(window, _WINDOW)


def test_shared_cursor_displacement_does_not_click_another_target(monkeypatch):
    from src.computer_use import windows_input as inputs
    gui = pytest.importorskip('win32gui')
    monkeypatch.setattr(gui, 'GetCursorPos', lambda: (80, 90))
    monkeypatch.setattr(inputs, 'move_cursor', lambda _: None)
    monkeypatch.setattr(inputs, 'mouse_event', lambda *_: pytest.fail('unexpected click'))
    with pytest.raises(ComputerUseError, match='Pointer moved'):
        inputs.click((50, 60), 'left', 1, None, lambda pos: None)


def test_foreground_switch_does_not_steal_focus_back(monkeypatch):
    from types import SimpleNamespace
    from src.computer_use import windows_state
    gui = pytest.importorskip('win32gui')
    monkeypatch.setattr(gui, 'GetForegroundWindow', lambda: 10)
    monkeypatch.setattr(windows_state, 'accepts_pointer', lambda *_: False)
    backend = backend_with_current_window()
    backend.activate = lambda *_: pytest.fail('unexpected activation')
    obs = SimpleNamespace(window=dict(is_foreground=True))
    with pytest.raises(ComputerUseError, match='Foreground changed'):
        backend.act('click', CURRENT_WINDOW, obs, {}, None)


@pytest.mark.parametrize('identity', [[123, 23024], (123, 23024)])
def test_timed_input_checks_native_thread_and_process_values(monkeypatch, identity):
    import sys
    from types import SimpleNamespace
    from src.computer_use import windows_timed_input as timed

    window = {**CURRENT_WINDOW, 'thread_id': 123}
    hwnd = window['id']
    focus = dict(foreground_id=hwnd, in_menu_mode=False, menu_owner_id=0)
    observation = SimpleNamespace(native_focus=focus, rect=(0, 0, 800, 600))
    backend = SimpleNamespace(_desktop_available=lambda: None, rectangle=lambda _: observation.rect)
    monkeypatch.setitem(sys.modules, 'win32gui', SimpleNamespace(
        GetForegroundWindow=lambda: hwnd, IsWindowEnabled=lambda _: True,
        IsWindowVisible=lambda _: True, IsIconic=lambda _: False))
    monkeypatch.setitem(sys.modules, 'win32api', SimpleNamespace(GetAsyncKeyState=lambda _: 0))
    process = SimpleNamespace(GetWindowThreadProcessId=lambda _: identity)
    monkeypatch.setitem(sys.modules, 'win32process', process)
    monkeypatch.setattr(timed.native, 'verify_keyboard', lambda *_: None)
    monkeypatch.setattr(timed.uia, 'verify_focus', lambda _: None)

    device = timed.WindowsTimedInput(backend, window, observation, {'space'})
    for changed in ([124, 23024], [123, 23025]):
        process.GetWindowThreadProcessId = lambda _, value=changed: value
        with pytest.raises(ComputerUseError, match='Target window identity changed'):
            device.check()


def test_relative_turn_recenters_via_setcursorpos_before_hitting_edge_or_overlay(monkeypatch):
    import sys
    from types import SimpleNamespace
    from src.computer_use.contracts import PointerAreaError
    from src.computer_use.realtime.policy import Box
    from src.computer_use import windows_timed_input as timed

    hwnd = CURRENT_WINDOW['id']
    cursor = [24, 300]
    recentered = []
    sent = []
    obscured_points = {(500, 120)}

    def window_from_point(pt):
        if pt in obscured_points or not (0 <= pt[0] < 800 and 0 <= pt[1] < 600):
            return 999999
        return hwnd

    def set_cursor(pt):
        recentered.append(pt)
        cursor[0], cursor[1] = pt

    def move_rel(dx, dy):
        sent.append((dx, dy))
        cursor[0] += dx
        cursor[1] += dy

    monkeypatch.setitem(sys.modules, 'win32gui', SimpleNamespace(
        GetForegroundWindow=lambda: hwnd, IsWindowEnabled=lambda _: True,
        IsWindowVisible=lambda _: True, IsIconic=lambda _: False,
        GetCursorPos=lambda: (cursor[0], cursor[1]),
        WindowFromPoint=window_from_point,
        GetAncestor=lambda h, _: h,
    ))
    monkeypatch.setitem(sys.modules, 'win32api', SimpleNamespace(
        GetAsyncKeyState=lambda _: 0, SetCursorPos=set_cursor,
    ))
    monkeypatch.setitem(sys.modules, 'win32process', SimpleNamespace(
        GetWindowThreadProcessId=lambda _: (123, 23024),
    ))
    monkeypatch.setattr(timed.native, 'verify_keyboard', lambda *_: None)
    monkeypatch.setattr(timed.uia, 'verify_focus', lambda _: None)
    monkeypatch.setattr(timed.uia, '_get_runtime', lambda: SimpleNamespace(call=lambda _: [1]))
    monkeypatch.setattr(timed.inputs, 'move_relative', move_rel)

    focus = dict(foreground_id=hwnd, in_menu_mode=False, menu_owner_id=0)
    obs = SimpleNamespace(native_focus=focus, focus=[1], rect=(0, 0, 800, 600), image_width=800, image_height=600)
    backend = SimpleNamespace(_desktop_available=lambda: None, rectangle=lambda _: obs.rect)
    device = timed.WindowsTimedInput(backend, {**CURRENT_WINDOW, 'thread_id': 123}, obs, set(), reflex=True)
    device.limit_pointer(Box(x=0, y=50, width=800, height=550))

    # 1) Approaching left edge triggers silent SetCursorPos recenter to viewport center (400, 325), no crash.
    for _ in range(100):
        device.relative(-15, 0)
    assert len(sent) == 100 and recentered and recentered[0] == (400, 325)

    # 2) Projected move into an overlay HWND (e.g. HUD stop pill) recenters before touching it.
    before = len(recentered)
    cursor[0], cursor[1] = 500, 130
    device.relative(0, -10)
    assert len(recentered) == before + 1 and recentered[-1] == (400, 325)

    # 3) If current cursor is already outside/obscured, never silently steal/recenter: raise PointerAreaError.
    before = len(recentered)
    cursor[0], cursor[1] = 500, 120
    with pytest.raises(PointerAreaError, match='obscured'):
        device.relative(5, 0)
    assert len(recentered) == before


def test_click_holds_across_frames_only_when_sample_across_frames_enabled(monkeypatch):
    import time
    from src.computer_use import windows_input as inputs

    gui = pytest.importorskip('win32gui')
    monkeypatch.setattr(gui, 'GetCursorPos', lambda: (50, 60))
    stamps = []
    monkeypatch.setattr(inputs, 'mouse_event', lambda flag, data=0: stamps.append((flag, time.perf_counter())))

    inputs.click((50, 60), 'left', 1, None, lambda pos: None, sample_across_frames=False)
    assert [f for f, _ in stamps] == [2, 4]
    assert (stamps[1][1] - stamps[0][1]) < 0.02

    stamps.clear()
    inputs.click((50, 60), 'left', 1, None, lambda pos: None, sample_across_frames=True)
    assert [f for f, _ in stamps] == [2, 4]
    assert (stamps[1][1] - stamps[0][1]) >= 0.035
