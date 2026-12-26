"""Unit tests for Computer Use Complex Mode MCP server, FlightRecorder, and Settings."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from nodes.agent_mcp_loader import list_available_mcp_server_options, load_mcp_server_definitions
from src.computer_use.complex_mcp import (
    ComplexPlan,
    ComplexTaskRunner,
    ComputerUseComplexStdioMcpServer,
    build_computer_use_complex_stdio_mcp_config,
)
from src.computer_use.complex_mcp.schemas import build_complex_tool_definitions
from src.computer_use.fast_actor.contracts import FastActorResult, GoalCheckResult
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.contracts import Box, InputSummary, LivePolicy, TimedAction
from src.computer_use.realtime.flight_recorder import FlightRecorder, probe_roi
from src.computer_use.realtime.session import CapturedView
from src.computer_use_settings import ComputerUseComplexSettings, ComputerUseSettings
from src.web_backend.settings_api import SettingsApiDomain


class FakeService:
    def __init__(self) -> None:
        self.backend = object()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.windows = [
            {'id': 1, 'title': 'Notepad', 'app': 'notepad.exe', 'is_foreground': False},
            {'id': 2, 'title': 'Phantom Blade Zero', 'app': 'PBZ.exe', 'is_foreground': True},
        ]

    def call(self, method: str, owner: str, args: dict[str, Any], cancel: Any) -> dict[str, Any]:
        self.calls.append((method, dict(args)))
        if method == 'list_windows':
            return {'windows': list(self.windows)}
        if method == 'activate_window':
            target_id = args['window']['id']
            for w in self.windows:
                w['is_foreground'] = (w['id'] == target_id)
            return {'activated': True}
        if method == 'get_window_state':
            return {
                'observation_id': 'obs-1',
                'width': 960,
                'height': 540,
                'screenshots': [{'mime_type': 'image/jpeg', 'base64_image': 'FAKEJPEG=='}],
            }
        raise AssertionError(f'Unexpected service method: {method}')

    def actor_reference(self, owner: str, obs_state: dict[str, Any], cancel: Any) -> tuple[dict[str, Any], Any]:
        return self.windows[1], SimpleNamespace(image_width=960, image_height=540)


class FakeLiveSession:
    created: list[FakeLiveSession] = []

    def __init__(
        self,
        backend: Any,
        window: dict[str, Any],
        obs: Any,
        allowed: frozenset[str],
        cancel: Any,
        *,
        on_frame: Any = None,
        max_encode_width: int = 960,
        jpeg_quality: int = 74,
    ) -> None:
        self.window = window
        self.allowed = allowed
        self.on_frame = on_frame
        self.started = False
        self.closed = False
        self.policies: list[LivePolicy] = []
        self.seq = 0
        FakeLiveSession.created.append(self)

    def start(self) -> None:
        self.started = True

    def close(self) -> None:
        self.closed = True

    def apply_policy(self, policy: LivePolicy) -> int:
        policy.check_controls(self.allowed)
        self.policies.append(policy)
        return len(self.policies)

    def wait_for_frame(self, after_seq: int = 0, timeout_sec: float = 2.0) -> CapturedView:
        self.seq = max(self.seq + 1, after_seq + 1)
        return CapturedView(
            seq=self.seq,
            at_ms=self.seq * 16,
            mime_type='image/jpeg',
            b64_data='LIVEFRAME==',
            width=960,
            height=540,
            input_summary=InputSummary(
                elapsed_ms=250,
                held_move=('w',),
                dispatched=['mouse_right'],
                active_mode='burst',
                mode_switches=['enter:burst'],
            ),
        )


class ScriptedCoach:
    def __init__(self, plans: list[ComplexPlan], verify_results: list[GoalCheckResult] | None = None) -> None:
        self._plans = list(plans)
        self._verify = list(verify_results or [GoalCheckResult(achieved=True, reason='Verified on screen.')])
        self.plan_calls: list[dict[str, Any]] = []
        self.verify_calls: list[dict[str, Any]] = []
        self.closed = False
        self.plan_event = threading.Event()

    def close(self) -> None:
        self.closed = True

    def plan_round(self, **kwargs: Any) -> ComplexPlan:
        self.plan_calls.append(dict(kwargs))
        self.plan_event.set()
        if self._plans:
            return self._plans.pop(0)
        return ComplexPlan(
            status='completed',
            diagnosis='All scripted rounds done.',
            goal_evidence='Final screen clear.',
        )

    def verify_goal(self, **kwargs: Any) -> GoalCheckResult:
        self.verify_calls.append(dict(kwargs))
        if self._verify:
            return self._verify.pop(0)
        return GoalCheckResult(achieved=True, reason='Verified.')


def _rpc(server: ComputerUseComplexStdioMcpServer, method: str, params: dict[str, Any] | None = None, req_id: int = 1) -> dict[str, Any]:
    raw = server.handle_line(json.dumps({'jsonrpc': '2.0', 'id': req_id, 'method': method, 'params': params or {}}))
    assert raw is not None
    return json.loads(raw)


def _decode_tool_json(result: dict[str, Any]) -> dict[str, Any]:
    assert result.get('isError') is False
    return json.loads(result['content'][0]['text'])


def test_complex_settings_and_runtime_metadata() -> None:
    cfg = ComputerUseSettings()
    assert cfg.complex.server_name == 'agentpark-computer-use-complex'
    assert cfg.complex.max_rounds == 12
    assert cfg.complex.verify_completion is True

    with pytest.raises(ValueError):
        ComputerUseComplexSettings(coach_provider_id='OPC_ShangHai', coach_model='')

    meta = SettingsApiDomain._settings_runtime_metadata(None, 'computer-use', cfg.model_dump())
    assert meta['complex_mcp_endpoint']['server_name'] == 'agentpark-computer-use-complex'
    assert meta['complex_mcp_endpoint']['args'] == ['-m', 'src.computer_use.complex_mcp']


def test_flight_recorder_probes_and_keyframes() -> None:
    bright = np.full((120, 200, 4), 190, dtype=np.uint8)
    # Draw a red HP bar in top-left ROI (x=10..110, y=10..20)
    bright[10:20, 10:110, :] = [10, 10, 235, 255]
    roi = Box(x=10, y=10, width=100, height=10)
    m1 = probe_roi(bright, (200, 120), roi)
    assert m1.bar_fill >= 0.85
    assert m1.red >= 0.85

    rec = FlightRecorder((200, 120), window_sec=10.0, max_keyframes=3, sample_interval_sec=0.08)
    rec.reset_round({'hp': roi})
    rec.record_frame(Frame(seq=1, captured=0.0, arrived=0.0, pixels=bright))

    # Drop HP bar and darken arena -> triggers dark_drop / bar_drop events and keyframes.
    time.sleep(0.09)
    dark = np.full((120, 200, 4), 30, dtype=np.uint8)
    dark[10:20, 10:40, :] = [10, 10, 235, 255]
    rec.record_frame(Frame(seq=2, captured=0.1, arrived=0.1, pixels=dark))
    rec.record_summary(InputSummary(active_mode='dark_evade', mode_switches=['enter:dark_evade'], reflex_log=['dark']))

    summary, kfs = rec.snapshot(latest_b64='LATEST==', latest_size=(200, 120))
    assert summary['sample_count'] >= 2
    assert any('dark_drop' in ev for ev in summary['events'])
    assert any('bar_drop:hp' in ev for ev in summary['events'])
    assert any('mode:enter:dark_evade' in ev for ev in summary['events'])
    assert 2 <= len(kfs) <= 3
    assert kfs[-1].reason == 'latest'


def test_complex_plan_contract_validation() -> None:
    from src.computer_use.complex_mcp.contracts import complex_plan_tool_schema

    schema = complex_plan_tool_schema(('w', 's', 'mouse_left'))['parameters']
    assert 'status' in schema['required'] and 'diagnosis' in schema['required']
    assert 'probe_rois' not in schema.get('required', [])
    policy_schema = [s for s in schema['properties']['policy']['anyOf'] if s.get('type') == 'object'][0]
    assert 'reflexes' not in policy_schema.get('required', [])

    with pytest.raises(ValueError):
        ComplexPlan(status='continue', diagnosis='Need policy', route='live_policy', policy=None)
    with pytest.raises(ValueError):
        ComplexPlan(status='continue', diagnosis='Need goal', route='fast_actor_live', fast_actor_goal='')
    with pytest.raises(ValueError):
        ComplexPlan(status='completed', diagnosis='Done', goal_evidence='')


def test_complex_mcp_tools_schema_compact_and_builtin_registration() -> None:
    tools = build_complex_tool_definitions()
    assert [t['name'] for t in tools] == ['cu_complex_start', 'cu_complex_status', 'cu_complex_stop']
    serialized = json.dumps(tools, ensure_ascii=False)
    assert len(serialized) < 2000

    name, cfg = build_computer_use_complex_stdio_mcp_config()
    assert name == 'agentpark-computer-use-complex'
    assert cfg['args'] == ['-m', 'src.computer_use.complex_mcp']

    options = list_available_mcp_server_options()
    values = {opt['value'] for opt in options}
    assert 'agentpark-computer-use' in values
    assert 'agentpark-computer-use-complex' in values

    defs = load_mcp_server_definitions(['agentpark-computer-use-complex'])
    assert len(defs) == 1
    assert defs[0].label == 'Computer Use (Complex Mode)'


def test_complex_runner_live_upsert_correction_and_verifier_retry() -> None:
    FakeLiveSession.created.clear()
    svc = FakeService()
    coach = ScriptedCoach(
        plans=[
            ComplexPlan(
                status='continue',
                diagnosis='Engaging boss with parry/burst.',
                strategy_note='Hold guard and punish',
                route='live_policy',
                policy=LivePolicy(actions=[TimedAction(control='mouse_right', at_ms=0, duration_ms=100)], repeat=True),
                review_after_sec=15,
            ),
            ComplexPlan(
                status='completed',
                diagnosis='Boss seems down.',
                route='live_policy',
                goal_evidence='Boss HP bar gone.',
            ),
            ComplexPlan(
                status='completed',
                diagnosis='Boss truly defeated.',
                route='live_policy',
                goal_evidence='Victory screen shown.',
            ),
        ],
        verify_results=[
            GoalCheckResult(achieved=False, reason='Boss still has 10% HP.'),
            GoalCheckResult(achieved=True, reason='Victory screen confirmed.'),
        ],
    )
    settings = ComputerUseSettings(
        complex=ComputerUseComplexSettings(max_rounds=8, round_review_sec=15, verify_completion=True)
    )
    runner = ComplexTaskRunner(
        service=svc,
        settings_loader=lambda: settings,
        session_factory=FakeLiveSession,
        coach_factory=lambda _cfg: coach,
    )
    server = ComputerUseComplexStdioMcpServer(runner=runner)

    try:
        start_res = _rpc(server, 'tools/call', {
            'name': 'cu_complex_start',
            'arguments': {'goal': 'Defeat Boss', 'window_hint': 'Phantom Blade Zero'},
        }, req_id=1)
        start_payload = _decode_tool_json(start_res['result'])
        assert start_payload['action'] == 'started'
        tid = start_payload['task_id']

        # Wait for Round 1 live_policy to be applied.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not (FakeLiveSession.created and FakeLiveSession.created[0].policies):
            time.sleep(0.02)
        assert len(FakeLiveSession.created) == 1
        assert FakeLiveSession.created[0].started is True
        assert FakeLiveSession.created[0].closed is False

        # Upsert cu_complex_start on the SAME window with a tactical hint -> wakes Coach immediately without recreating session!
        upd_res = _rpc(server, 'tools/call', {
            'name': 'cu_complex_start',
            'arguments': {
                'goal': 'Defeat Boss',
                'window_hint': 'Phantom Blade Zero',
                'hint': 'Dodge red slam instead of blocking',
            },
        }, req_id=2)
        upd_payload = _decode_tool_json(upd_res['result'])
        assert upd_payload['action'] == 'updated'
        assert upd_payload['task_id'] == tid
        assert upd_payload['revision'] == 2

        # Wait for task to finish (round 2 rejected by verifier -> round 3 accepted!).
        status_res = _rpc(server, 'tools/call', {
            'name': 'cu_complex_status',
            'arguments': {'task_id': tid, 'wait_sec': 5.0, 'include_image': True},
        }, req_id=3)
        for _ in range(30):
            payload = _decode_tool_json(status_res['result'])
            if payload['state'] == 'completed':
                break
            time.sleep(0.08)
            status_res = _rpc(server, 'tools/call', {
                'name': 'cu_complex_status',
                'arguments': {'task_id': tid, 'include_image': True},
            }, req_id=4)

        final_payload = _decode_tool_json(status_res['result'])
        assert final_payload['state'] == 'completed'
        assert len(status_res['result']['content']) == 2
        assert status_res['result']['content'][1]['type'] == 'image'
        # Same single LiveGameSession stayed alive across upsert correction and closed cleanly on completion!
        assert len(FakeLiveSession.created) == 1
        assert FakeLiveSession.created[0].closed is True
        assert coach.closed is True
        assert len(coach.verify_calls) == 2
        assert any('Dodge red slam' in note for note in coach.plan_calls[1]['steering_notes'])
    finally:
        runner.close_all()


def test_complex_runner_fast_actor_route_and_eof_cleanup() -> None:
    FakeLiveSession.created.clear()
    svc = FakeService()
    actor_calls: list[dict[str, Any]] = []

    def fake_actor_runner(**kwargs: Any) -> FastActorResult:
        actor_calls.append(kwargs)
        return FastActorResult(
            status='completed',
            summary='Clicked Continue button.',
            steps_executed=2,
            final_observation={'screenshots': [{'mime_type': 'image/jpeg', 'base64_image': 'POSTACTOR=='}]},
        )

    coach = ScriptedCoach(
        plans=[
            ComplexPlan(
                status='continue',
                diagnosis='On title menu.',
                route='fast_actor_live',
                fast_actor_goal='Click Continue to enter game',
                fast_actor_steps=4,
            ),
            ComplexPlan(
                status='continue',
                diagnosis='Now in arena.',
                route='live_policy',
                policy=LivePolicy(move=['w']),
                review_after_sec=30,
            ),
        ],
    )
    settings = ComputerUseSettings(complex=ComputerUseComplexSettings(max_rounds=6, verify_completion=False))
    runner = ComplexTaskRunner(
        service=svc,
        settings_loader=lambda: settings,
        session_factory=FakeLiveSession,
        coach_factory=lambda _cfg: coach,
        actor_runner=fake_actor_runner,
    )
    server = ComputerUseComplexStdioMcpServer(runner=runner)

    # Start via serve() and let EOF trigger close_all() cleanup!
    stdin = io.StringIO(
        json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}}) + '\n'
        + json.dumps({
            'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
            'params': {'name': 'cu_complex_start', 'arguments': {'goal': 'Play game', 'window_hint': 'Phantom Blade Zero'}},
        }) + '\n'
    )
    stdout = io.StringIO()
    rc = server.serve(stdin=stdin, stdout=stdout)
    assert rc == 0
    lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert len(lines) == 2
    assert lines[0]['result']['serverInfo']['name'] == 'agentpark-computer-use-complex'
    # fast_actor_live must run window-scoped UI pilot (controls=None so click/key tools work on in-game menus).
    if actor_calls:
        assert actor_calls[0]['controls'] is None
        assert actor_calls[0]['config'].scope == 'window'
    # After EOF, every LiveGameSession must be closed cleanly.
    for sess in FakeLiveSession.created:
        assert sess.closed is True


def test_complex_mcp_subprocess_stdio_smoke() -> None:
    proc = subprocess.Popen(
        [sys.executable, '-m', 'src.computer_use.complex_mcp'],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding='utf-8',
    )
    assert proc.stdin is not None and proc.stdout is not None
    req1 = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2024-11-05'}})
    req2 = json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}})
    out, err = proc.communicate(req1 + '\n' + req2 + '\n', timeout=15)
    assert proc.returncode == 0, f'stderr={err}'
    replies = [json.loads(line) for line in out.splitlines() if line.strip()]
    assert len(replies) == 2
    assert replies[0]['result']['serverInfo']['name'] == 'agentpark-computer-use-complex'
    assert [t['name'] for t in replies[1]['result']['tools']] == [
        'cu_complex_start',
        'cu_complex_status',
        'cu_complex_stop',
    ]


def test_flight_recorder_motion_and_stuck_early_wakeup() -> None:
    from src.computer_use.complex_mcp.live_hold import hold_live_policy_round
    from src.computer_use.complex_mcp.task_state import ComplexTask
    from src.computer_use.fast_actor.vision_chat_compat import chat_completions_thinking_disabled

    assert chat_completions_thinking_disabled({'type': 'kimi'}) is True
    assert chat_completions_thinking_disabled({'type': 'openai', 'thinking': 'disabled'}) is True

    static_frame = np.full((120, 200, 4), 120, dtype=np.uint8)
    rec = FlightRecorder(
        (200, 120),
        sample_interval_sec=0.08,
        stuck_motion_threshold=0.018,
        stuck_hold_sec=0.25,
    )
    rec.reset_round(monitor_move=True, move_duration_sec=5.0, grace_sec=0.05)
    for i in range(6):
        rec.record_frame(Frame(seq=i + 1, captured=i * 0.1, arrived=i * 0.1, pixels=static_frame))
        time.sleep(0.09)

    assert rec.is_stuck() is True
    summary, _ = rec.snapshot()
    assert summary['stuck'] is True
    assert summary['avg_motion'] < 0.01
    assert any('stuck_obstacle' in ev for ev in summary['events'])

    # Verify horizontal pan_shift_pct, vertical tilt_shift_pct, and pan-aligned world_shift.
    from src.computer_use.realtime.flight_recorder import (
        estimate_camera_and_world_shift,
        estimate_pan_and_world_shift,
        estimate_pan_shift_pct,
    )

    base_thumb = np.zeros((36, 64), dtype=np.float32)
    base_thumb[12:20, 28:36] = 220.0
    panned_right_thumb = np.roll(base_thumb, -16, axis=1)  # scene shifts left by 16/64 = +25% camera pan right
    assert estimate_pan_shift_pct(base_thumb, panned_right_thumb) == pytest.approx(25.0, abs=2.0)
    pan_pct, w_shift_pan = estimate_pan_and_world_shift(base_thumb, panned_right_thumb)
    assert pan_pct == pytest.approx(25.0, abs=2.0)
    assert w_shift_pan < 0.01  # pure camera pan should report ~0 world translation

    tilted_down_thumb = np.roll(base_thumb, -9, axis=0)  # scene shifts up by 9/36 = +25% camera tilt down
    pan_t, tilt_t, _ = estimate_camera_and_world_shift(base_thumb, tilted_down_thumb)
    assert pan_t == pytest.approx(0.0, abs=2.0)
    assert tilt_t == pytest.approx(25.0, abs=3.0)

    translated_thumb = base_thumb.copy()
    translated_thumb[:20, 10:54] = 180.0  # scene geometry genuinely expands in upper 60%
    _, w_shift_move = estimate_pan_and_world_shift(base_thumb, translated_thumb)
    assert w_shift_move > 0.2

    # Verify lower-40% avatar animation alone does NOT mask stuck_obstacle on a short 1.2s move!
    rec_short = FlightRecorder(
        (200, 120),
        sample_interval_sec=0.08,
        stuck_motion_threshold=0.015,
        stuck_hold_sec=0.25,
    )
    rec_short.reset_round(monitor_move=True, move_duration_sec=1.2, grace_sec=0.45)
    for i in range(11):
        f = np.full((120, 200, 4), 110, dtype=np.uint8)
        f[80:, :, :3] = 250 if (i % 2 == 0) else 20  # flapping avatar in lower third only
        rec_short.record_frame(Frame(seq=i + 1, captured=i * 0.1, arrived=i * 0.1, pixels=f))
        time.sleep(0.09)
    assert rec_short.is_stuck() is True

    # Verify hold_live_policy_round interrupts immediately when stuck_event fires.
    FakeLiveSession.created.clear()
    sess = FakeLiveSession(object(), {'id': 2, 'title': 'PBZ'}, object(), frozenset({'w', 'shift', 'space', 'move_relative'}), None)
    task = ComplexTask(
        task_id='cx-stuck', window={'id': 2, 'title': 'PBZ'}, goal='Move',
        mode_hint='game', controls=('w', 'shift'), record_path='', max_rounds=4,
    )
    t0 = time.monotonic()

    def _trigger_stuck() -> None:
        time.sleep(0.18)
        rec.stuck_event.set()

    threading.Thread(target=_trigger_stuck, daemon=True).start()
    _, feedback = hold_live_policy_round(
        task,
        live_session=sess,
        flight=rec,
        policy=LivePolicy(move=['w', 'shift'], move_ms=3000),
        probe_rois=None,
        hold_sec=10.0,
        last_seq=0,
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0
    assert feedback['interrupted_by'] == 'stuck_obstacle'
    assert feedback['stuck'] is True
    assert 'world_shift' in feedback
    assert 'opening_actions' in feedback
    assert sess.policies[-1].move == []

    # Verify pure short camera turn trims dead idle wait instead of blocking full hold_sec.
    rec.reset_round()
    t_cam = time.monotonic()
    _, cam_fb = hold_live_policy_round(
        task,
        live_session=sess,
        flight=rec,
        policy=LivePolicy(camera_dx=120, camera_ms=180),
        probe_rois=None,
        hold_sec=10.0,
        last_seq=0,
    )
    assert (time.monotonic() - t_cam) < 1.5
    assert cam_fb['camera_dx_dy'] == [120, 0]
    assert 'pan_shift_pct' in cam_fb
    assert 'world_shift' in cam_fb

    # Verify finite opening_actions (TimedAction at_ms/duration_ms) works cleanly and trims idle tail.
    from src.computer_use.realtime.contracts import TimedAction

    rec.reset_round()
    t_open = time.monotonic()
    _, open_fb = hold_live_policy_round(
        task,
        live_session=sess,
        flight=rec,
        policy=LivePolicy(
            opening_actions=[TimedAction(control='space', at_ms=100, duration_ms=140)],
            move=['w'],
            move_ms=300,
        ),
        probe_rois=None,
        hold_sec=10.0,
        last_seq=0,
    )
    assert (time.monotonic() - t_open) < 1.6
    assert open_fb['opening_actions'] == ['space']


def test_complex_schema_omits_review_after_ms_and_tracks_turn_only_stall() -> None:
    from src.computer_use.complex_mcp.contracts import complex_plan_tool_schema

    schema = complex_plan_tool_schema(('w', 'a', 's', 'd', 'move_relative'))
    policy_prop = schema['parameters']['properties']['policy']
    for branch in (policy_prop, *(policy_prop.get('anyOf') or [])):
        if isinstance(branch, dict) and isinstance(branch.get('properties'), dict):
            assert 'review_after_ms' not in branch['properties']

    FakeLiveSession.created.clear()
    svc = FakeService()
    coach = ScriptedCoach(
        plans=[
            ComplexPlan(
                status='continue', diagnosis='Turn 1', route='live_policy',
                policy=LivePolicy(camera_dx=120, camera_ms=100), review_after_sec=2,
            ),
            ComplexPlan(
                status='continue', diagnosis='Turn 2', route='live_policy',
                policy=LivePolicy(camera_dx=-90, camera_ms=100), review_after_sec=2,
            ),
            ComplexPlan(
                status='continue', diagnosis='Walk now', route='live_policy',
                policy=LivePolicy(move=['w'], move_ms=150), review_after_sec=2,
            ),
            ComplexPlan(
                status='completed', diagnosis='Done', goal_evidence='Walked out',
            ),
        ],
    )
    settings = ComputerUseSettings(complex=ComputerUseComplexSettings(max_rounds=6, verify_completion=False))
    runner = ComplexTaskRunner(
        service=svc,
        settings_loader=lambda: settings,
        session_factory=FakeLiveSession,
        coach_factory=lambda _cfg: coach,
    )
    try:
        server = ComputerUseComplexStdioMcpServer(runner=runner)
        start_res = _rpc(server, 'tools/call', {
            'name': 'cu_complex_start',
            'arguments': {'goal': 'Exit doorway', 'window_hint': 'Phantom Blade Zero'},
        }, req_id=10)
        tid = _decode_tool_json(start_res['result'])['task_id']
        for _ in range(40):
            st = _decode_tool_json(_rpc(server, 'tools/call', {
                'name': 'cu_complex_status', 'arguments': {'task_id': tid, 'include_image': False},
            }, req_id=11)['result'])
            if st['state'] == 'completed':
                break
            time.sleep(0.1)
        assert st['state'] == 'completed'
        # Round 3 receives feedback from Round 2 (2nd consecutive turn-only round) with turn_only_rounds=2 + warning.
        round3_sub = coach.plan_calls[2]['last_sub_result']
        assert round3_sub['turn_only_rounds'] == 2
        assert 'Turn-only stall' in round3_sub['warning']
        # Round 4 receives feedback from Round 3 (moved with w), resetting turn_only_rounds.
        round4_sub = coach.plan_calls[3]['last_sub_result']
        assert 'turn_only_rounds' not in round4_sub
    finally:
        runner.close_all()


def test_complex_steering_hint_is_one_shot_and_archived() -> None:
    FakeLiveSession.created.clear()
    svc = FakeService()
    coach = ScriptedCoach(
        plans=[
            ComplexPlan(
                status='continue', diagnosis=f'Step {i}', route='live_policy',
                policy=LivePolicy(move=['w'], move_ms=80), review_after_sec=2,
            )
            for i in range(1, 4)
        ] + [ComplexPlan(status='completed', diagnosis='Done', goal_evidence='Finished')],
    )
    settings = ComputerUseSettings(complex=ComputerUseComplexSettings(max_rounds=8, verify_completion=False))
    runner = ComplexTaskRunner(
        service=svc,
        settings_loader=lambda: settings,
        session_factory=FakeLiveSession,
        coach_factory=lambda _cfg: coach,
    )
    try:
        server = ComputerUseComplexStdioMcpServer(runner=runner)
        start_res = _rpc(server, 'tools/call', {
            'name': 'cu_complex_start',
            'arguments': {'goal': 'Walk down', 'hint': 'Turn left once', 'window_hint': 'Phantom Blade Zero'},
        }, req_id=20)
        tid = _decode_tool_json(start_res['result'])['task_id']
        for _ in range(60):
            st = _decode_tool_json(_rpc(server, 'tools/call', {
                'name': 'cu_complex_status', 'arguments': {'task_id': tid, 'include_image': False},
            }, req_id=21)['result'])
            if st['state'] == 'completed':
                break
            time.sleep(0.1)
        assert st['state'] == 'completed'
        # One-shot hint is delivered ONLY on Round 1; Round 2+ receives empty steering_notes and archived applied_hints!
        assert any('Turn left once' in n for n in coach.plan_calls[0]['steering_notes'])
        assert coach.plan_calls[1]['steering_notes'] == []
        assert any('Turn left once' in n for n in coach.plan_calls[1].get('applied_hints', []))
        assert coach.plan_calls[2]['steering_notes'] == []
    finally:
        runner.close_all()


def test_input_driver_sequences_large_camera_turn_before_walking() -> None:
    from src.computer_use.realtime.contracts import Box
    from src.computer_use.realtime.input_driver import InputDriver

    class _FakeDevice:
        def __init__(self) -> None:
            self.events: list[tuple[float, str, Any]] = []
            self.now = 0.0

        def limit_pointer(self, area: Box) -> None:
            pass

        def check(self) -> None:
            pass

        def verify_reflex(self, control: str, area: Box | None, mode: str) -> bool:
            return True

        def reflex_edge(self, control: str, down: bool) -> None:
            self.events.append((round(self.now, 3), control, down))

        def relinquish_reflex(self, control: str) -> None:
            pass

        def relative(self, dx: int, dy: int) -> None:
            self.events.append((round(self.now, 3), 'cam', (dx, dy)))

    dev = _FakeDevice()
    drv = InputDriver(dev, Box(x=0, y=0, width=960, height=540), frozenset({'w', 'move_relative'}), clock=lambda: dev.now)
    # Non-repeating locomotion with |camera_dx|>=60 must finish camera turn BEFORE pressing 'w'.
    drv.apply_policy(LivePolicy(move=['w'], move_ms=300, camera_dx=120, camera_ms=200))
    assert not any(ev[1] == 'w' for ev in dev.events)
    for step in range(1, 35):
        dev.now = step * 0.02
        drv.tick()
    cam_times = [t for t, k, _ in dev.events if k == 'cam']
    w_down = [t for t, k, v in dev.events if k == 'w' and v is True]
    w_up = [t for t, k, v in dev.events if k == 'w' and v is False]
    assert cam_times and w_down and w_up
    assert max(cam_times) <= w_down[0]
    assert w_up[0] - w_down[0] >= 0.28
    drv.release_all()


def test_window_lease_preempts_older_controller(tmp_path: Any) -> None:
    from src.computer_use.complex_mcp.window_lease import WindowLease

    lease1 = WindowLease('hwnd-999', owner='proc-old', task_id='cx-old', lease_dir=tmp_path)
    lease2 = WindowLease('hwnd-999', owner='proc-new', task_id='cx-new', lease_dir=tmp_path)
    lease1.claim()
    assert lease1.check_owner() == (True, None)

    lease2.claim()
    still_owner, rival = lease1.check_owner()
    assert still_owner is False
    assert isinstance(rival, dict) and rival['task_id'] == 'cx-new'
    assert 'cx-new' in WindowLease.preempted_message(rival)

    # Older controller releasing must NOT remove the newer controller's lease file!
    lease1.release()
    assert lease2.check_owner() == (True, None)
    lease2.release()
    assert not list(tmp_path.glob('win-*.json'))


def test_goal_check_allows_detailed_reason_and_pitch_warning_on_gimbal_pin() -> None:
    from src.computer_use.complex_mcp.live_hold import hold_live_policy_round
    from src.computer_use.complex_mcp.task_state import ComplexTask
    from src.computer_use.fast_actor.contracts import GoalCheckResult

    long_reason = 'Confirmed checkpoint reached: ' + ('detailed visual evidence ' * 18)
    assert 300 < len(long_reason) < 800
    checked = GoalCheckResult(achieved=True, reason=long_reason)
    assert checked.achieved is True

    class _ZeroTiltFlight:
        def reset_round(self, *args: Any, **kwargs: Any) -> None:
            pass

        def is_stuck(self) -> bool:
            return False

        def record_summary(self, *args: Any, **kwargs: Any) -> None:
            pass

        def snapshot(self) -> tuple[dict[str, Any], list[Any]]:
            return {'avg_motion': 0.01, 'pan_shift_pct': 0.0, 'tilt_shift_pct': 0.0, 'world_shift': 0.01, 'stuck': False}, []

    task = ComplexTask(
        task_id='cx-pitch', window={'id': 'w1', 'title': 'Game'}, goal='Test',
        mode_hint='game', controls=('w', 'move_relative'), record_path='', max_rounds=6,
    )
    sess = FakeLiveSession(None, task.window, None, frozenset({'w', 'move_relative'}), None)
    _, fb_up = hold_live_policy_round(
        task, live_session=sess, flight=_ZeroTiltFlight(),
        policy=LivePolicy(camera_dy=-60, camera_ms=100), probe_rois=None, hold_sec=0.1, last_seq=0,
    )
    assert 'UPPER' in str(fb_up.get('pitch_warning') or '') and '+55' in str(fb_up.get('pitch_warning') or '')

    _, fb_down = hold_live_policy_round(
        task, live_session=sess, flight=_ZeroTiltFlight(),
        policy=LivePolicy(camera_dy=60, camera_ms=100), probe_rois=None, hold_sec=0.1, last_seq=0,
    )
    assert 'LOWER' in str(fb_down.get('pitch_warning') or '') and '-55' in str(fb_down.get('pitch_warning') or '')




