"""Tests for Default Free Desktop Mode (full-screen unrestricted cross-window operation)."""
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

from PIL import Image
import pytest

from functions import computer_use_tools as cu_tools
from src.computer_use.action_inputs import ActionInputs
from src.computer_use.contracts import ComputerUseError, Observation, PointerFeedback, PointerPoint
from src.computer_use.desktop_surface import (
    DESKTOP_APP_ID,
    DESKTOP_WINDOW_ID,
    act_desktop,
    desktop_rect,
    desktop_target,
    is_desktop_target,
)
from src.computer_use.fast_actor import FastActorConfig, FastActorDecision, FastDesktopActor
from src.computer_use.fast_actor import runtime as fast_runtime
from src.computer_use.service import ComputerUseService
from src.computer_use.windows_timed_input import WindowsTimedInput


WIN_A = {
    'id': 101,
    'pid': 1001,
    'app': 'notepad.exe',
    'process_started': '2026-01-01T00:00:00+00:00',
    'title': 'Notes - Notepad',
    'is_foreground': True,
    'enabled': True,
}
WIN_B = {
    'id': 202,
    'pid': 2002,
    'app': 'calc.exe',
    'process_started': '2026-01-01T00:00:00+00:00',
    'title': 'Calculator',
    'is_foreground': False,
    'enabled': True,
}


class FakeDesktopBackend:
    """Deterministic backend supporting both full-desktop surface and single-window targets."""

    def __init__(self):
        self.epoch = 1
        self.windows = [dict(WIN_A), dict(WIN_B)]
        self.activated: list[int] = []
        self.launched: list[str] = []
        self.actions: list[tuple[int, str, dict]] = []
        self.observed_targets: list[int] = []
        self._desktop_img = Image.new('RGB', (1280, 720), (30, 60, 90))
        self._window_img = Image.new('RGB', (640, 480), (90, 40, 30))

    @contextmanager
    def access(self, cancel):
        yield

    def current_epoch(self):
        return self.epoch

    def bump_epoch(self):
        self.epoch += 1
        return self.epoch

    def desktop_target(self):
        fg = next((w for w in self.windows if w.get('is_foreground')), self.windows[0])
        return desktop_target(foreground_title=fg['title'], foreground_id=fg['id'])

    def list_windows(self):
        return [dict(w) for w in self.windows]

    def resolve(self, window):
        if is_desktop_target(window):
            return self.desktop_target()
        for item in self.windows:
            if item['id'] == window.get('id'):
                return dict(item)
        raise ComputerUseError(f"Unknown window {window!r}")

    def rectangle(self, window):
        if is_desktop_target(window):
            return (0, 0, 1280, 720)
        return (100, 80, 740, 560)

    def observe(self, window, include_text, max_elements, cancel):
        self.observed_targets.append(window['id'])
        return {
            'accessibility': None,
            'elements': [],
            'focus': None,
            'root_id': None,
            'native_focus': None,
            'related_windows': [],
            'transient_windows': [],
            'z_order': {window['id']: 0},
            'pointer_screen': (200, 150),
        }

    def capture(self, window, rect, cancel):
        if is_desktop_target(window):
            return self._desktop_img.copy()
        return self._window_img.copy()

    def activate(self, window):
        if is_desktop_target(window):
            return
        self.activated.append(window['id'])
        for item in self.windows:
            item['is_foreground'] = item['id'] == window['id']

    def launch(self, app):
        self.launched.append(app)
        return {'app': app, 'pid': 3003}

    def act(self, action, window, observation, args, cancel):
        self.actions.append((observation.window['id'], action, dict(args)))
        # Simulate foreground switching on desktop click to prove desktop mode never blocks cross-window steps.
        if is_desktop_target(observation.window) and action == 'click':
            for item in self.windows:
                item['is_foreground'] = item['id'] == WIN_B['id']
            return PointerFeedback((PointerPoint('click', int(args['x']), int(args['y'])),))
        return None


class ScriptedVisionClient:
    def __init__(self, decisions: list[FastActorDecision]):
        self._decisions = list(decisions)
        self.prompts: list[str] = []

    def decide(self, *, prompt_text, images, cancel=None, mode='drive', on_step=None):
        self.prompts.append(prompt_text)
        decision = self._decisions.pop(0)
        if on_step is not None and decision.kind == 'act_sequence' and decision.steps:
            for step in decision.steps:
                on_step(step)
        return decision


def test_desktop_target_identity():
    target = desktop_target(foreground_title='Editor', foreground_id=77)
    assert is_desktop_target(target)
    assert target['id'] == DESKTOP_WINDOW_ID == 0
    assert target['app'] == DESKTOP_APP_ID
    assert target['scope'] == 'desktop'
    assert target['foreground_id'] == 77
    assert not is_desktop_target(WIN_A)
    assert not is_desktop_target(None)


def test_service_defaults_to_full_desktop_and_allows_cross_window_sequence():
    backend = FakeDesktopBackend()
    service = ComputerUseService(backend=backend)

    obs = service.call('get_window_state', 'agent-1', {}, None)
    assert obs['capture_scope'] == 'full_desktop_screen'
    assert is_desktop_target(obs['window'])
    assert (obs['window_width'], obs['window_height']) == (1280, 720)

    # Omit window on direct tools -> reuses bound desktop observation.
    click_res = service.call(
        'click',
        'agent-1',
        {'observation_id': obs['observation_id'], 'x': 500, 'y': 680},
        None,
    )
    assert click_res['capture_scope'] == 'full_desktop_screen'
    assert backend.actions[0][0] == DESKTOP_WINDOW_ID
    assert backend.actions[0][1] == 'click'

    # Multi-step cross-window sequence succeeds even as foreground flips mid-sequence.
    seq_res = service.call(
        'act_sequence',
        'agent-1',
        {
            'observation_id': click_res['observation_id'],
            'steps': [
                {'action': 'click', 'x': 200, 'y': 300},
                {'action': 'type_text', 'text': 'hello'},
                {'action': 'press_key', 'key': 'enter'},
            ],
        },
        None,
    )
    assert seq_res['capture_scope'] == 'full_desktop_screen'
    assert [a[1] for a in backend.actions[1:]] == ['click', 'type_text', 'press_key']

    # 1:1 native ROI crop works on desktop observation without specifying window.
    roi_res = service.call(
        'inspect_region',
        'agent-1',
        {'observation_id': seq_res['observation_id'], 'x': 100, 'y': 100, 'width': 200, 'height': 150},
        None,
    )
    assert roi_res['roi']['width'] == 200
    assert roi_res['roi']['height'] == 150


def test_act_desktop_rejects_background_uia_and_element_index(monkeypatch):
    obs = SimpleNamespace(rect=(0, 0, 1280, 720), window=desktop_target())
    backend = SimpleNamespace(_desktop_available=lambda: None)
    monkeypatch.setattr('src.computer_use.desktop_surface.desktop_rect', lambda w=None: (0, 0, 1280, 720))

    with pytest.raises(ComputerUseError, match='Background UIA actions require a specific window'):
        act_desktop(backend, obs, 'set_value', {'element_index': 1, 'text': 'x'}, None)

    with pytest.raises(ComputerUseError, match='Desktop scope uses visual coordinates'):
        act_desktop(backend, obs, 'click', {'element_index': 2}, None)


def test_act_desktop_offsets_secondary_monitor_coordinates(monkeypatch):
    clicked: list[tuple[tuple[int, int], bool]] = []
    mon2 = (1920, 0, 3840, 1080)
    target = desktop_target(foreground_title='App on Mon 2', foreground_id=55, monitor_rect=mon2)
    obs = SimpleNamespace(rect=mon2, window=target)
    backend = SimpleNamespace(_desktop_available=lambda: None)

    monkeypatch.setattr('src.computer_use.desktop_surface._active_monitor_rects', lambda: [(0, 0, 1920, 1080), mon2])
    monkeypatch.setattr(
        'src.computer_use.desktop_surface.inputs.click',
        lambda pt, btn, cnt, cancel, guard, **kw: (guard(pt), clicked.append((pt, bool(kw.get('sample_across_frames'))))),
    )

    assert desktop_rect(target) == mon2
    feedback = act_desktop(backend, obs, 'click', {'x': 120, 'y': 340}, None)
    assert clicked == [((2040, 340), True)]
    assert feedback is not None and feedback.points[0].screen_x == 2040 and feedback.points[0].screen_y == 340


def test_act_desktop_press_key_uses_frame_sampling(monkeypatch):
    chords: list[tuple[str, bool]] = []
    target = desktop_target()
    obs = SimpleNamespace(rect=(0, 0, 1920, 1080), window=target)
    backend = SimpleNamespace(_desktop_available=lambda: None)
    monkeypatch.setattr('src.computer_use.desktop_surface.desktop_rect', lambda w=None: (0, 0, 1920, 1080))
    monkeypatch.setattr(
        'src.computer_use.desktop_surface.inputs.chord',
        lambda key, cancel, guard, **kw: (guard(), chords.append((key, bool(kw.get('sample_across_frames'))))),
    )

    act_desktop(backend, obs, 'press_key', {'key': 'f'}, None)
    assert chords == [('f', True)]


def test_windows_timed_input_supports_desktop_target_without_native_focus(monkeypatch):
    key_events: list[tuple[int, int]] = []
    rel_events: list[tuple[int, int]] = []
    target = desktop_target(monitor_rect=(0, 0, 1920, 1080))
    obs = Observation(
        owner='agent-1',
        window=target,
        rect=(0, 0, 1920, 1080),
        elements=[],
        focus=None,
        created=0.0,
        generation=1,
        has_image=True,
        native_focus=None,
        refresh_window=target,
        options={'capture_mode': 'window'},
        image_width=1280,
        image_height=720,
    )
    backend = SimpleNamespace(
        _desktop_available=lambda: None,
        rectangle=lambda w: (0, 0, 1920, 1080),
    )
    monkeypatch.setattr('win32api.GetAsyncKeyState', lambda vk: 0)
    monkeypatch.setattr('win32gui.GetCursorPos', lambda: (960, 540))
    monkeypatch.setattr('src.computer_use.windows_timed_input.inputs.key_event', lambda vk=0, flags=0: key_events.append((vk, flags)))
    monkeypatch.setattr('src.computer_use.windows_timed_input.inputs.move_relative', lambda dx, dy: rel_events.append((dx, dy)))

    timed = WindowsTimedInput(backend, target, obs, {'w'})
    timed.key('w', True)
    timed.key('w', False)
    timed.relative(40, -10)
    assert key_events == [(ord('W'), 0), (ord('W'), 2)]
    assert rel_events == [(40, -10)]

    with pytest.raises(ComputerUseError, match='Realtime reflex requires a single-window target'):
        WindowsTimedInput(backend, target, obs, {'w'}, reflex=True)


def test_action_inputs_wait_only_stream_has_origin():
    inputs = ActionInputs(desktop_target(), None)
    inputs.completed('wait', 0)
    receipt = inputs.receipt()
    assert receipt['input_events'] == []
    assert receipt['controls']['at_ms'] >= 0


def test_fast_wide_turn_and_area_optional_hold_mouse():
    from src.computer_use.timed_input import compile_timeline
    edges = compile_timeline(
        [
            {'action': 'move_relative', 'dx': 1200, 'dy': 0},
            {'action': 'hold_mouse', 'mouse_button': 'right', 'duration_ms': 600, 'at_ms': 0},
        ],
        image_size=(1280, 720),
    )
    motion = [e for e in edges if e.key is None]
    assert sum(e.dx for e in motion) == 1200
    # Default ~2000 counts/sec brisk turn: 1200 counts finishes in 600ms (4x faster than legacy 2400ms).
    assert motion[-1].at_ms == 600
    mouse_edges = [e for e in edges if e.key == 'mouse_right']
    assert len(mouse_edges) == 2 and mouse_edges[0].area is not None
    assert (mouse_edges[0].area.width, mouse_edges[0].area.height) == (1280, 720)


def test_desktop_timed_relative_allows_large_turns_near_edge(monkeypatch):
    recenters: list[tuple[int, int]] = []
    monkeypatch.setattr('win32api.SetCursorPos', recenters.append)
    rel_events: list[tuple[int, int]] = []
    target = desktop_target(monitor_rect=(0, 0, 1920, 1080))
    obs = Observation(
        owner='agent-1',
        window=target,
        rect=(0, 0, 1920, 1080),
        elements=[],
        focus=None,
        created=0.0,
        generation=1,
        has_image=True,
        native_focus=None,
        refresh_window=target,
        options={'capture_mode': 'window'},
        image_width=1280,
        image_height=720,
    )
    backend = SimpleNamespace(
        _desktop_available=lambda: None,
        rectangle=lambda w: (0, 0, 1920, 1080),
    )
    monkeypatch.setattr('win32api.GetAsyncKeyState', lambda vk: 0)
    monkeypatch.setattr('win32gui.GetCursorPos', lambda: (1900, 540))
    monkeypatch.setattr('src.computer_use.windows_timed_input.inputs.move_relative', lambda dx, dy: rel_events.append((dx, dy)))

    timed = WindowsTimedInput(backend, target, obs, set())
    timed.relative(300, 0)
    assert recenters == [(960, 540)]
    assert rel_events == [(300, 0)]


def test_act_desktop_move_crosses_dual_monitors_and_supports_win_key(monkeypatch):
    from src.computer_use import windows_input as wi

    moved_points: list[tuple[int, int]] = []
    target = desktop_target(monitor_rect=(0, 0, 1920, 1080))
    obs = SimpleNamespace(rect=(0, 0, 1920, 1080), window=target)
    backend = SimpleNamespace(_desktop_available=lambda: None)
    monkeypatch.setattr(
        'src.computer_use.desktop_surface._active_monitor_rects',
        lambda: [(0, 0, 1920, 1080), (1920, 0, 3840, 1080)],
    )
    monkeypatch.setattr('win32gui.GetCursorPos', lambda: (2800, 600))
    monkeypatch.setattr('src.computer_use.windows_input.move_cursor', lambda pt: moved_points.append(pt))

    act_desktop(backend, obs, 'move', {'x': 400, 'y': 500, 'duration_ms': 60}, None)
    assert moved_points and moved_points[-1] == (400, 500)

    pressed_vks: list[tuple[int, int]] = []
    monkeypatch.setattr('src.computer_use.windows_input.key_event', lambda vk=0, scan=0, flags=0: pressed_vks.append((vk, flags)))
    wi.chord('win+tab', None, lambda: None)
    assert pressed_vks == [(0x5B, 0), (9, 0), (9, 2), (0x5B, 2)]


def test_combat_aim_gate_and_pitch_cap_and_transient_fg0(monkeypatch):
    from src.computer_use.realtime.drive_contracts import (
        Drive,
        DriveMatch,
        MAX_POLICY_PITCH_COUNTS,
        select_attack_button,
    )
    from src.computer_use.realtime.policy import Box

    assert MAX_POLICY_PITCH_COUNTS <= 180.0
    d = Drive(view='track', keys=[], target=Box(x=10, y=10, width=40, height=40), button='mouse_left')
    # Reject firing when target is >24% off-center; allow once centered within 24%.
    off_center = DriveMatch(
        score=0.9, x=100, y=100, scale=1.0, anchor_score=0.95,
        generation=1, offset=0.35, box_norm=(0.1, 0.1, 0.2, 0.2),
    )
    centered = DriveMatch(
        score=0.9, x=100, y=100, scale=1.0, anchor_score=0.95,
        generation=1, offset=0.18, box_norm=(0.1, 0.1, 0.2, 0.2),
    )
    assert select_attack_button(d, off_center, found=True, confirmed=True, down=set()) is None
    assert select_attack_button(d, centered, found=True, confirmed=True, down=set()) == 'mouse_left'

    # WindowsTimedInput.check() tolerates a brief transient HWND=0 transition.
    fg_seq = iter([0, 0, 101])
    win = dict(WIN_A, thread_id=77)
    obs = Observation(
        owner='agent-1', window=win, rect=(0, 0, 800, 600), elements=[], focus=(1, 2),
        created=0.0, generation=1, has_image=True,
        native_focus={'foreground_id': 101, 'in_menu_mode': False, 'menu_owner_id': 0},
        refresh_window=win, options={'capture_mode': 'window'}, image_width=800, image_height=600,
    )
    backend = SimpleNamespace(_desktop_available=lambda: None, rectangle=lambda w: (0, 0, 800, 600))
    monkeypatch.setattr('win32gui.GetForegroundWindow', lambda: next(fg_seq, 101))
    monkeypatch.setattr('win32gui.IsWindowEnabled', lambda h: True)
    monkeypatch.setattr('win32gui.IsWindowVisible', lambda h: True)
    monkeypatch.setattr('win32gui.IsIconic', lambda h: False)
    monkeypatch.setattr('win32process.GetWindowThreadProcessId', lambda h: (77, 1001))
    monkeypatch.setattr('src.computer_use.windows_timed_input.native.verify_keyboard', lambda h, nf: None)
    monkeypatch.setattr('src.computer_use.windows_timed_input.uia.verify_focus', lambda o: None)
    monkeypatch.setattr('win32api.GetAsyncKeyState', lambda vk: 0)

    timed = WindowsTimedInput(backend, win, obs, {'w'})
    assert timed.hwnd == 101


def test_drive_snapshot_exposes_consecutive_searches_and_arrived():
    from src.computer_use.realtime.drive import DriveScheduler
    from src.computer_use.realtime.drive_contracts import Drive, SEARCH_STEP_COUNTS, SEARCH_SWEEP_RATE

    assert SEARCH_SWEEP_RATE >= 2400.0 and SEARCH_STEP_COUNTS >= 1800.0
    scope = SimpleNamespace(controls=('w', 'move_relative'), max_ms=None)
    sched = DriveScheduler(SimpleNamespace(), SimpleNamespace(), 0.0, scope)
    sched._consecutive_searches = 2
    sched._arrived = True
    snap = sched.state_snapshot()
    assert snap['consecutive_searches'] == 2
    assert snap['arrived'] is True


def test_local_obstacle_sidestep_when_stuck_running_forward():
    from src.computer_use.realtime.drive_contracts import Drive, DriveMatch, resolve_wanted_controls

    d = Drive(view='pan', keys=['w'])
    stuck_match = DriveMatch(
        score=0.9, x=50, y=50, scale=1.0, anchor_score=0.95,
        generation=1, offset=0.1, stuck=True,
    )
    wanted, _ = resolve_wanted_controls(
        d, button=None, chunk_controls=set(), suppress_move=False,
        found=True, is_reflex_chunk=False, down={'w'},
        scope_controls=('w', 'a', 's', 'd', 'move_relative'),
        yaw_since_move=0.0, facing_align_until=0.0,
        next_press=0.0, release_at=0.0, now=1.0, match=stuck_match,
    )
    assert 'w' in wanted and 'd' in wanted


def test_live_gameplay_view_builds_final_frame_evidence():
    import cv2
    import numpy as np
    from src.computer_use.fast_actor.gameplay import Gameplay, GameplayView
    from src.computer_use.realtime.capture import Frame

    img = np.full((120, 160, 3), 80, dtype=np.uint8)
    ok, png = cv2.imencode('.png', img)
    assert ok
    obs = Observation(
        owner='a', window=WIN_A, rect=(0, 0, 160, 120), elements=[], focus=None,
        created=0.0, generation=1, has_image=True, native_focus=None,
        refresh_window=WIN_A, options={'image_profile': 'fast', 'capture_mode': 'window'},
        image_width=160, image_height=120, reference_image=png.tobytes(),
    )
    gp = Gameplay(
        window=WIN_A, observation_id='obs-1',
        area={'x': 10, 'y': 10, 'width': 100, 'height': 80},
        controls=['w', 'move_relative'], continuous=True,
    )
    view = GameplayView(gp, obs)
    frame = Frame(seq=42, captured=1.0, arrived=1.01, pixels=np.full((120, 160, 4), 120, dtype=np.uint8))
    ev = view.live_evidence(frame, 12)
    assert ev is not None and ev['window'] == {'id': WIN_A['id']}
    assert ev['screenshots'][0]['seq'] == 42 and ev['screenshots'][0]['base64_image']


def test_fast_actor_defaults_to_free_desktop_mode_and_keeps_desktop_on_select_window():
    backend = FakeDesktopBackend()
    service = ComputerUseService(backend=backend)
    vision = ScriptedVisionClient([
        FastActorDecision(
            kind='act_sequence',
            summary='Click taskbar and type',
            steps=[{'action': 'click', 'x': 420, 'y': 700}],
        ),
        FastActorDecision(
            kind='select_window',
            summary='Bring Calculator to front',
            window_id=WIN_B['id'],
        ),
        FastActorDecision(kind='done', summary='Completed across desktop windows'),
    ])
    actor = FastDesktopActor(service=service, vision_client=vision, config=FastActorConfig(max_steps=5))

    result = actor.run(goal='Switch to Calculator and verify', owner='agent-1', window_hint='Calculator')

    assert result.status == 'completed'
    # Hinted non-foreground window was activated, while all observations stayed full desktop.
    assert WIN_B['id'] in backend.activated
    assert all(target_id == DESKTOP_WINDOW_ID for target_id in backend.observed_targets)
    assert 'Free Desktop Mode' in vision.prompts[0]
    assert 'Calculator' in vision.prompts[0]


def test_fast_actor_guide_mode_never_activates_windows():
    backend = FakeDesktopBackend()
    service = ComputerUseService(backend=backend)
    vision = ScriptedVisionClient([
        FastActorDecision(kind='select_window', summary='Inspect Calculator', window_id=WIN_B['id']),
        FastActorDecision(kind='done', summary='Guide inspection complete'),
    ])
    actor = FastDesktopActor(
        service=service,
        vision_client=vision,
        config=FastActorConfig(max_steps=4, mode='guide'),
    )

    result = actor.run(goal='Check Calculator state', owner='agent-1', window_hint='Calculator')

    assert result.status == 'completed'
    assert backend.activated == []
    assert backend.actions == []


def test_fast_actor_explicit_window_scope_and_launch_app_desktop_refresh():
    backend = FakeDesktopBackend()
    service = ComputerUseService(backend=backend)
    vision_win = ScriptedVisionClient([
        FastActorDecision(kind='done', summary='Scoped to Notepad'),
    ])
    actor_win = FastDesktopActor(
        service=service,
        vision_client=vision_win,
        config=FastActorConfig(max_steps=3, scope='window'),
    )
    res_win = actor_win.run(goal='Inspect Notepad only', owner='agent-1', window_hint='Notepad')
    assert res_win.status == 'completed'
    assert backend.observed_targets == [WIN_A['id']]

    # Desktop scope launch_app immediately refreshes full desktop screenshot.
    backend2 = FakeDesktopBackend()
    service2 = ComputerUseService(backend=backend2)
    vision_launch = ScriptedVisionClient([
        FastActorDecision(kind='launch_app', summary='Open Paint', app='mspaint.exe'),
        FastActorDecision(kind='done', summary='Paint opened on desktop'),
    ])
    actor_desktop = FastDesktopActor(
        service=service2,
        vision_client=vision_launch,
        config=FastActorConfig(max_steps=4, scope='desktop'),
    )
    res_launch = actor_desktop.run(goal='Open Paint', owner='agent-1')
    assert res_launch.status == 'completed'
    assert backend2.launched == ['mspaint.exe']
    assert backend2.observed_targets == [DESKTOP_WINDOW_ID, DESKTOP_WINDOW_ID]


def test_dispatch_fast_task_defaults_desktop_and_forces_window_for_background(desktop_defaults, monkeypatch):
    seen_configs: list[FastActorConfig] = []

    class _StubActor:
        def __init__(self, service, vision_client, *, config):
            seen_configs.append(config)

        def run(self, **kwargs):
            return SimpleNamespace(to_tool_payload=lambda: {'status': 'completed', 'summary': 'ok'})

    monkeypatch.setattr(fast_runtime, 'FastDesktopActor', _StubActor)
    monkeypatch.setattr(fast_runtime, 'OpenAIResponsesFastVisionClient', lambda config: object())
    monkeypatch.setattr(fast_runtime, 'get_service', lambda: SimpleNamespace(backend=FakeDesktopBackend(), call=lambda *a, **k: {'windows': []}))
    monkeypatch.setattr(fast_runtime, 'current_tool_task', lambda: object())
    monkeypatch.setattr(fast_runtime, 'owner_for_agent', lambda agent: 'u1')
    monkeypatch.setattr(fast_runtime, 'cancel_source_from_agent', lambda agent: None)
    monkeypatch.setattr(fast_runtime, 'report_tool_progress', lambda *a, **k: None)

    agent = object()
    fast_runtime.dispatch_fast_task(goal='Free desktop', agent=agent)
    fast_runtime.dispatch_fast_task(goal='Explicit window', scope='window', agent=agent)
    fast_runtime.dispatch_fast_task(goal='Bg UIA', mode='background', scope='desktop', agent=agent)

    assert [c.scope for c in seen_configs] == ['desktop', 'window', 'window']


def test_tool_declarations_expose_free_desktop_defaults():
    start_props = cu_tools.start_desktop_task_declaration['function']['parameters']['properties']
    assert start_props['scope']['enum'] == ['desktop', 'window']
    assert start_props['scope']['default'] == 'desktop'
    all_controls, controls = start_props['controls']['anyOf']
    assert all_controls == {'type': 'string', 'enum': ['all']}
    allowed = controls['items']['enum']
    assert controls['maxItems'] == len(set(allowed)) == len(allowed)
    assert {'enter', 'up', 'down', 'left', 'right'} <= set(allowed)
    from src.computer_use.fast_actor.gameplay import Gameplay
    assert Gameplay.model_json_schema()['properties']['controls']['maxItems'] == len(allowed)

    for name in ('get_window_state', 'click', 'drag', 'scroll', 'press_key', 'type_text'):
        decl = getattr(cu_tools, f'{name}_declaration')
        req = decl['function']['parameters'].get('required', [])
        assert 'window' not in req
