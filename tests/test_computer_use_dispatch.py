"""Deadline, shared pointer, HUD and observation boundaries without touching the live desktop."""
from contextlib import contextmanager
import json
import sys
import threading
from types import SimpleNamespace

import numpy as np
from PIL import Image
import pytest

from src.runtime_cancellation import CancellationRequested
from src.computer_use import observations, observation_store, windows_input as pointer
from src.computer_use.contracts import ComputerUseError
from src.computer_use.human_guard import HumanInterruptToken
from src.computer_use.overlay_hud import DesktopOverlayHud
from src.computer_use.service import ComputerUseService
from src.computer_use.windows_uia_runtime import AutomationRuntime


WINDOW = dict(id=3, app='play', title='test', pid=42, process_started='now', is_foreground=True)


def test_smooth_path_tracks_absolute_time_and_skips_missed_samples(monkeypatch):
    now, path, guarded = [0.], [], []
    def sleep(seconds):
        now[0] += seconds
    def move(point):
        path.append((now[0], point))
        if len(path) == 3:
            now[0] += .028  # simulate thread descheduling during a native call
    monkeypatch.setattr(pointer, 'move_cursor', move)
    pointer._path((0, 180), (240, 60), .1, None, guarded.append, clock=lambda: now[0], sleep=sleep)
    assert guarded == [p for _, p in path]
    assert len(path) == 9
    for at, (x, y) in path:
        assert x == round(at*2400) and y == 180-round(at*1200)
    assert path[-1] == (.1, (240, 60))
    assert all(after[0]-before[0] > .008 for before, after in zip(path, path[1:]))


def test_no_teleport_before_same_point_click_and_no_repeat_on_shared_cursor_motion(monkeypatch):
    here, moves, buttons = [(4, 2)], [], []
    def move(point):
        here[0] = point
        moves.append(point)
    monkeypatch.setitem(sys.modules, 'win32gui', SimpleNamespace(GetCursorPos=lambda: here[0]))
    monkeypatch.setattr(pointer, 'move_cursor', move)
    monkeypatch.setattr(pointer, 'mouse_event', buttons.append)
    pointer.click((4, 2), 'left', 1, None, lambda _: None)
    assert not moves and buttons == [2, 4]
    pointer.click((7, 5), 'right', 1, None, lambda _: None)
    assert moves == [(7, 5)] and buttons == [2, 4, 8, 16]
    checks = []
    def guard(point):
        checks.append(point)
        if len(checks) == 2:
            here[0] = (14, 31)
    with pytest.raises(ComputerUseError, match='off target'):
        pointer.click((9, 6), 'left', 1, None, guard)
    assert moves[-1] == (9, 6) and len(buttons) == 4


def test_guard_can_cancel_between_samples_and_drag_always_releases(monkeypatch):
    cancel = threading.Event()
    log = []
    monkeypatch.setitem(sys.modules, 'win32gui', SimpleNamespace(GetCursorPos=lambda: (0, 0)))
    monkeypatch.setattr(pointer, 'mouse_event', log.append)
    monkeypatch.setattr(pointer, 'move_cursor', log.append)
    def guard(point):
        if point not in ((0, 0), (300, 200)):
            cancel.set()
    with pytest.raises(CancellationRequested):
        pointer.drag((0, 0), (300, 200), 500, cancel, guard)
    assert log == [(0, 0), 2, 4]


def test_chord_avoids_unintended_shortcuts_and_releases_on_cancellation(monkeypatch):
    events = []
    def edge(vk, flags=0):
        events.append((vk, flags))
    monkeypatch.setattr(pointer, 'key_event', edge)
    for held in (0x10, 0x11, 0x12, 0x1B, 0x5B, 0x5C):
        with pytest.raises(ComputerUseError):
            pointer.chord('Escape', None, lambda: None, is_down=lambda key: key == held)
    assert not events
    pointer.chord('Control_L+a', None, lambda: None, is_down=lambda key: bool(events) and key == 0x11)
    assert events == [(162, 0), (65, 0), (65, 2), (162, 2)]
    cancel = threading.Event()
    monkeypatch.setattr(pointer, 'time', SimpleNamespace(perf_counter=lambda: 0., sleep=lambda _: cancel.set()))
    with pytest.raises(CancellationRequested):
        pointer.chord('i', cancel, lambda: None, sample_across_frames=True)
    assert events[-2:] == [(73, 0), (73, 2)]


@contextmanager
def slow_hud(tmp_path):
    statuses = []
    blocked, resume = threading.Event(), threading.Event()
    token = HumanInterruptToken()
    def command(payload):
        statuses.append(payload['text'])
        if payload['text'] == 'busy':
            blocked.set()
            assert resume.wait(4)
        return dict(ok=True, hud_visible=payload['visible'] and payload['text'] != 'failed')
    host = SimpleNamespace(command=command, mailbox=tmp_path, close=lambda: None)
    hud = DesktopOverlayHud(host_factory=lambda: host)
    try:
        hud.start(token, required=True, label='confirmed')
        assert statuses == ['confirmed']
        hud.update_status('busy')
        assert blocked.wait(2)
        yield hud, statuses, resume, token
    finally:
        resume.set()
        hud.close()


def wait_stop(token):
    signalled = threading.Event()
    unregister = token.signal.register(signalled.set)
    try:
        return signalled.wait(1)
    finally:
        unregister()


def test_slow_hud_cannot_block_stop_or_accumulate_cosmetic_commands(tmp_path):
    with slow_hud(tmp_path) as (hud, statuses, resume, token):
        for i in range(200):
            hud.update_status(str(i))
        assert statuses == ['confirmed', 'busy']
        temp = tmp_path/'stop.tmp'
        temp.write_text(json.dumps({'id': 'stop'}), encoding='utf-8')
        temp.replace(tmp_path/'stop.json')
        assert wait_stop(token) and token.reason == 'hud_stop_button'
        resume.set()
        with hud._updates:
            assert hud._updates.wait_for(lambda: len(statuses) == 3, 1)
        hud.hide()
        hud.update_status('stale')
        assert statuses == ['confirmed', 'busy', '199', '']


def test_required_hud_failure_invalidates_active_token(tmp_path):
    with slow_hud(tmp_path) as (hud, statuses, resume, token):
        hud.update_status('failed')
        resume.set()
        assert wait_stop(token) and token.reason == 'guard_failed'


def test_com_timeout_cancels_queued_probe_without_killing_mta():
    runtime = AutomationRuntime(object, lambda _: None)
    release, entered = threading.Event(), threading.Event()
    stale = []
    def blocked(_):
        entered.set()
        release.wait(3)
    def run():
        runtime.call(blocked)
    first = threading.Thread(target=run)
    first.start()
    try:
        assert entered.wait(1)
        with pytest.raises(TimeoutError):
            runtime.call(lambda _: stale.append('late'), timeout=.01)
        release.set()
        first.join(2)
        assert runtime.call(lambda _: 42, timeout=1) == 42 and not stale
    finally:
        release.set()
        first.join()
        runtime.close()


def test_reference_limit_counts_binary_bytes_and_eviction_preserves_ui_credentials(monkeypatch):
    pixels = np.random.default_rng(7).integers(0, 256, size=(120, 240, 3), dtype=np.uint8)
    backend = SimpleNamespace(resolve=lambda w: w, rectangle=lambda w: (0, 0, 240, 120),
                              observe=lambda *_: {}, capture=lambda *_: Image.fromarray(pixels))
    service = ComputerUseService(backend)
    def state(owner, **options):
        return service.call('get_window_state', owner, dict(window=WINDOW, image_profile='crisp', **options))
    first = state('one')
    size = len(service.observations[first['observation_id']].reference_image)
    assert len(first['screenshots'][0]['base64_image']) > size
    monkeypatch.setattr(observations, 'MAX_REFERENCE_BYTES', size)
    monkeypatch.setattr(observation_store, 'MAX_RETAINED_BYTES', size)
    second = state('two')
    assert service.actor_reference('two', second, None)[1].reference_image
    assert service.observations[first['observation_id']].has_image
    with pytest.raises(ComputerUseError, match='evicted'):
        service.actor_reference('one', first, None)
    monkeypatch.setattr(observations, 'MAX_REFERENCE_BYTES', size-1)
    third = state('three')
    with pytest.raises(ComputerUseError, match='exceeds'):
        service.actor_reference('three', third, None)
    visible = state('four', capture_mode='visible_region')
    with pytest.raises(ComputerUseError, match='foreground window'):
        service.actor_reference('four', visible, None)
