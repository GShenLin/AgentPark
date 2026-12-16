"""Exercise visual interruptions during an outstanding review, with no real input or network."""
from contextlib import contextmanager
import json
from threading import Event
from time import perf_counter
from types import SimpleNamespace

import numpy as np
import pytest

from src.computer_use import runtime
from src.computer_use.fast_actor import loop, reflex, vision_client
from src.computer_use.fast_actor.live import Decision
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.drive_vision import StatusMonitor
from src.desktop_annotations.host import AnnotationHost
from src.runtime_cancellation import CancellationRequested
from src.tool.base_tool import BaseTool
from src.tool.tool_tasks import tool_task_scope
from tests.test_computer_use_actor_plans import ANCHOR, AREA, Source, check_private, game, run_actor, select
from tests.test_computer_use_live import live, wait_for

STATUS = dict(x=90, y=92, width=40, height=16)


def test_flicker_is_not_a_persistent_change():
    monitor = StatusMonitor()
    pixels = np.full((16, 40, 4), 100, np.uint8)
    assert [monitor.observe(img) for img in (pixels, pixels*2, pixels, pixels+2)] == [0]*4
    pixels[:, :10] = 0
    assert [monitor.observe(pixels) for _ in range(4)] == [0, 1, 1, 1]


@pytest.mark.parametrize('reason', ['status_changed', 'scene_gap', 'tracking_lost', 'permanent'])
def test_replan_after_visual_interrupt(game, monkeypatch, reason):
    service, device = game
    triggered = Event()
    marks = {}
    calls = []
    turns = []
    device.relative = lambda dx, dy: turns.append(dx)

    class Interrupted(Source):
        @contextmanager
        def run(self, token):
            put = self.frames.put
            def render(frame):
                if triggered.is_set():
                    marks.setdefault('first', perf_counter())
                    if reason == 'status_changed':
                        frame.pixels[92:108, 90:130, :3] = 200
                    elif reason == 'tracking_lost':
                        frame.pixels[60:80, 62:82, :3] = 30
                    elif reason == 'permanent' or perf_counter()-marks['first'] < .06:
                        frame.pixels[24:44, 36:56, :3] = 30
                put(frame)
            self.frames.put = render
            with super().run(token):
                yield

    monkeypatch.setattr(reflex, 'WgcStream', Interrupted)
    def decide(**kwargs):
        check_private(kwargs['images'], kwargs['prompt_text'])
        calls.append(kwargs['prompt_text'])
        if len(calls) == 1:
            track = reason == 'tracking_lost'
            target = dict(x=30, y=40, width=20, height=20) if track else None
            return Decision(kind='drive', summary='follow', drive=Drive(view='track' if track else 'pan',
                            target=target, keys=['w'], button='mouse_left', hold_ms=320, interval_ms=400))
        if len(calls) == 2:
            wait_for(lambda: ('mouse_left', True) in device.events)
            triggered.set()
            wait_for(kwargs['cancel'].is_set)
            marks['released'] = perf_counter()
            assert ('w', False) in device.events and ('mouse_left', False) in device.events
            if reason == 'status_changed':
                # A non-cooperative provider returning stale success must not end the task.
                return Decision(kind='done', summary='obsolete')
            raise CancellationRequested()
        if len(calls) == 3:
            marks['review'] = perf_counter()
            assert reason in calls[-1] and 'obsolete' not in calls[-1]
            if reason == 'tracking_lost':
                count = len(turns)
                wait_for(lambda: len(turns) > count + 3)
                assert device.events.count(('mouse_left', True)) == 1
            return Decision(kind='drive', summary='new state', drive=Drive(view='pan', keys=['a']))
        return Decision(kind='done', summary='verified')

    result = run_actor(service, SimpleNamespace(decide_live=decide), gameplay=live(service, status_region=STATUS))
    stats = result.turn_timings[0].reflex
    assert stats['interrupts'] == stats['discarded_reviews'] == 1, result
    assert result.to_tool_payload()['live']['interrupts'] == 1
    assert not stats['held'] and device.events.count(('w', True)) == 1
    if reason == 'permanent':
        assert result.status == 'blocked' and len(calls) == 2 and stats['reason'] == 'scene_lost'
    else:
        assert result.status == 'completed' and result.summary == 'verified', result
        assert device.events[-2:] == [('a', True), ('a', False)]
        print(reason, 'release/review ms', [round((marks[k]-marks['first'])*1000) for k in ('released','review')])


def test_live_tool_uses_owned_observation_and_cropped_review(game, monkeypatch, tmp_path):
    service, backend = game
    monkeypatch.setattr(loop, 'DesktopOverlayHud', lambda: SimpleNamespace(
        start=lambda *a, **kw: True, update_status=lambda *a, **kw: None, hide=lambda: None, close=lambda: None))
    reviews = []
    def respond(client, **kw):
        if not reviews:
            check_private(kw['images'], kw['prompt_text'])
        reviews.append(kw['tool']['name'])
        return json.dumps(dict(kind='done', summary='verified'))
    monkeypatch.setattr(vision_client.OpenAIResponsesFastVisionClient, '_request_function', respond)
    agent = SimpleNamespace(config={}, _agentpark_node_directory=str(tmp_path))
    agent.tools = tools = BaseTool(agent)
    tools.addTool('computer_use_tools')
    with tool_task_scope(agent):
        scope = select(service, runtime.owner_for_agent(agent))
        assert 'start_desktop_task' in tools.function_map
        assert 'run_desktop_task' not in tools.function_map and 'start_live_game' not in tools.function_map
        task = tools.execute_tool_result('start_desktop_task', dict(goal='test', observation_id=scope.observation_id,
            area=AREA, anchor=ANCHOR, controls=['move_relative'], status_region=STATUS))
        assert task.status == 'running', task.result
        data = tools.execute_tool_result('wait_tool_task', dict(task_id=task.result['task_id'], wait_seconds=5))
        response = json.loads(data.model_output())
        assert response['actor_status'] == 'completed', response
        assert reviews == ['live_game'] and not backend.events

        # One-step live launch without observation_id / area / anchor auto-observes foreground window.
        backend.pixels[2:18, 4:24] = 220
        backend.pixels[5:14, 8:16] = 20
        auto_task = tools.execute_tool_result('start_desktop_task', dict(
            goal='one-step live', controls=['move_relative', 'w', 'mouse_left']))
        assert auto_task.status == 'running', auto_task.result
        auto_data = tools.execute_tool_result('wait_tool_task', dict(task_id=auto_task.result['task_id'], wait_seconds=5))
        auto_resp = json.loads(auto_data.model_output())
        assert auto_resp['actor_status'] == 'completed', auto_resp
        assert reviews == ['live_game', 'live_game']


def test_hud_can_reply_while_previous_ack_is_still_open(tmp_path):
    host = AnnotationHost.__new__(AnnotationHost)
    host.mailbox = tmp_path
    host.process = SimpleNamespace(poll=lambda: None)
    previous = tmp_path / 'response-ready.json'
    previous.write_text('{"ok":true,"id":"ready"}', encoding='utf-8')
    with previous.open('rb'):
        (tmp_path/'response-next.json').write_text('{"ok":true,"id":"next"}', encoding='utf-8')
        assert host._receive('next', .5)['ok']
        (tmp_path/'response-fatal.json').write_text('{"ok":false,"id":"fatal","error":"gone"}', encoding='utf-8')
        with pytest.raises(RuntimeError, match='gone'):
            host._receive('next', .5)


def test_brief_engine_hitch_keeps_controls_and_in_flight_review_alive():
    from src.computer_use.realtime.drive import DriveMatch, DriveScheduler
    from src.computer_use.realtime.policy import Signal, Tuning

    now = [1.0]
    events = []
    device = SimpleNamespace(
        verify_reflex=lambda *a: True,
        reflex_edge=lambda k, down: events.append((k, down)),
        check=lambda: None,
        relative=lambda dx, dy: None,
    )
    inputs = SimpleNamespace(dispatched=lambda *a: None)
    scope = SimpleNamespace(max_ms=None, area=AREA)
    scheduler = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: now[0])
    tuning = Tuning(threshold=0.78)
    cancelled = lambda: False

    def make_signal(seq, t):
        return Signal(
            revision=1, seq=seq, captured=t, arrived=t, since=1.0, streak=2,
            match=DriveMatch(score=0.95, x=40, y=30, scale=1.0, anchor_score=0.95, generation=1, offset=0.0),
            controls=(),
        )

    scheduler.pending = (1, Drive(view='pan', keys=['w'], yaw=0))
    sig1 = make_signal(1, 1.0)
    scheduler.tick(sig1, 1, tuning, cancelled)
    assert events == [('w', True)] and scheduler.interrupts == 0
    in_flight_cancel = scheduler.invalidated

    # Simulate a 220 ms UE5 HitStop / GC hitch (above 180ms LIVE_EDGE_MAX_AGE, below 350ms tolerance).
    now[0] = 1.22
    scheduler.tick(sig1, 1, tuning, cancelled)
    assert scheduler.interrupts == 0
    assert not in_flight_cancel.is_set()
    assert events == [('w', True)]

    # Fresh frame arrives after hitch: seamless continuation.
    now[0] = 1.24
    sig2 = make_signal(2, 1.23)
    scheduler.tick(sig2, 1, tuning, cancelled)
    assert scheduler.interrupts == 0 and events == [('w', True)]

    # Genuine >350 ms freeze still triggers scene_gap and releases controls safely.
    now[0] = 1.65
    scheduler.tick(sig2, 1, tuning, cancelled)
    assert scheduler.interrupts == 1 and scheduler.last_interrupt == 'scene_gap'
    assert in_flight_cancel.is_set() and events == [('w', True), ('w', False)]


def test_live_camera_turn_and_pipeline_survive_ue5_frame_latency():
    from src.computer_use.realtime.capture import WgcStream
    from src.computer_use.realtime.drive import DriveMatch, DriveScheduler, LIVE_FRAME_GAP_TOLERANCE
    from src.computer_use.realtime.policy import Box, Signal, Tracker, Tuning

    # 1) Default WgcStream drops 140ms late frames; live-configured WgcStream accepts them.
    frame = SimpleNamespace(width=144, height=96, timespan=10_000_000, frame_buffer=np.zeros((96, 144, 4), np.uint8))
    strict_stream = WgcStream(dict(id=1), SimpleNamespace(rect=(0, 0, 144, 96)))
    strict_stream._publish(frame, 1.14)
    assert strict_stream.total == 0 and strict_stream.stale_frames == 1

    live_stream = WgcStream(dict(id=1), SimpleNamespace(rect=(0, 0, 144, 96)), max_frame_age=LIVE_FRAME_GAP_TOLERANCE)
    live_stream._publish(frame, 1.14)
    assert live_stream.total == 1 and live_stream.stale_frames == 0

    # 2) Live Tracker preserves onset & streak across a 160ms hitch without spurious scene_gap.
    anchor = Box(x=0, y=0, width=20, height=20)
    tracker = Tracker(anchor, max_frame_gap=LIVE_FRAME_GAP_TOLERANCE)
    tuning = Tuning(threshold=0.78)
    ctrl = dict(player_available=True, held=dict(player=[], agent=[]), events=[])
    m = DriveMatch(score=0.95, x=4, y=4, scale=1.0, anchor_score=0.95, generation=1, offset=0.0)
    s1 = tracker.observe(1, 1.00, 0, m, ctrl, tuning, captured=1.00)
    s2 = tracker.observe(2, 1.03, 0, m, ctrl, tuning, captured=1.03)
    s3 = tracker.observe(3, 1.19, 0, m, ctrl, tuning, captured=1.19)
    assert s2.streak == 2 and s3.streak == 3 and s3.since == s1.since

    # 3) DriveScheduler turn path never aborts with stale_edge on 95ms or 210ms device.check() latency,
    #    and clamps dt after a hitch so the camera never whips violently.
    now = [1.0]
    events, turns = [], []
    check_delay = [0.0]

    def check():
        now[0] += check_delay[0]

    device = SimpleNamespace(
        verify_reflex=lambda *a: True,
        reflex_edge=lambda k, down: events.append((k, down)),
        check=check,
        relative=lambda dx, dy: turns.append((dx, dy)),
    )
    scheduler = DriveScheduler(device, SimpleNamespace(dispatched=lambda *a: None), 0.0,
                               SimpleNamespace(max_ms=None, area=AREA), clock=lambda: now[0])
    default_drive = Drive(view='pan', keys=['w'], yaw=400, button='mouse_left')
    assert default_drive.hold_ms == 70 and default_drive.interval_ms == 300
    scheduler.pending = (1, default_drive)

    def sig(seq, captured):
        return Signal(revision=1, seq=seq, captured=captured, arrived=captured, since=1.0, streak=2,
                      match=DriveMatch(score=0.95, x=4, y=4, scale=1.0, anchor_score=0.95, generation=1, offset=None),
                      controls=())

    scheduler.tick(sig(1, 1.0), 1, tuning, lambda: False)
    assert events == [('w', True), ('mouse_left', True)]

    # Normal UE5 32fps turn with 95ms total frame age after device.check(): turns smoothly, no stale_edge!
    now[0] = 1.08
    check_delay[0] = 0.015
    scheduler.tick(sig(2, 1.00), 1, tuning, lambda: False)
    assert scheduler.stop_reason is None and scheduler.interrupts == 0
    assert len(turns) == 1 and 0 < turns[0][0] <= 20  # dt clamped <= 50ms -> max 400*0.05 = 20 counts

    # Transient 210ms spike during device.check(): skips that turn edge without stale_edge or releasing W!
    now[0] = 1.15
    check_delay[0] = 0.070
    scheduler.tick(sig(3, 1.01), 1, tuning, lambda: False)
    assert scheduler.stop_reason is None and scheduler.interrupts == 0
    assert len(turns) == 1 and ('w', False) not in events


def test_async_camera_tracks_yaw_and_pitch_and_sweeps_fast_on_search():
    from src.computer_use.realtime.drive import DriveMatch, DriveScheduler
    from src.computer_use.realtime.policy import Signal, Tuning

    now = [1.0]
    turns = []
    device = SimpleNamespace(
        verify_reflex=lambda *a: True,
        reflex_edge=lambda k, down: None,
        check=lambda: None,
        relative=lambda dx, dy: turns.append((dx, dy)),
    )
    scheduler = DriveScheduler(device, SimpleNamespace(dispatched=lambda *a: None), 0.0,
                               SimpleNamespace(max_ms=None, area=AREA), clock=lambda: now[0])
    tuning = Tuning(threshold=0.78)
    scheduler.pending = (1, Drive(view='track', keys=[], pitch_enabled=True, target=dict(x=20, y=20, width=20, height=20)))

    def make_sig(seq, t, offset, offset_y):
        return Signal(revision=1, seq=seq, captured=t, arrived=t, since=1.0, streak=2,
                      match=DriveMatch(score=0.95, x=4, y=4, scale=1.0, anchor_score=0.95,
                                       generation=1, offset=offset, offset_y=offset_y),
                      controls=())

    # Apply policy at t=1.0
    scheduler.tick(make_sig(1, 1.0, 0.5, 0.6), 1, tuning, lambda: False)
    # 20ms later: off-center right (+0.5) and low (+0.6) -> both positive dx and positive dy!
    now[0] = 1.02
    scheduler.tick(make_sig(2, 1.02, 0.5, 0.6), 1, tuning, lambda: False)
    assert len(turns) == 1
    dx, dy = turns[0]
    assert dx >= 10 and dy > 0  # 0.5 * 1125 * 0.02 = 11 counts yaw, 0.6 * 260 * 0.02 = 3 counts pitch

    # Target leaves view -> fast local reacquisition sweep (1400 counts/sec = 28 counts in 20ms), pitch=0.
    now[0] = 1.04
    scheduler.tick(make_sig(3, 1.04, None, None), 1, tuning, lambda: False)
    assert len(turns) == 2 and turns[1][0] >= 20 and turns[1][1] == 0


def test_curl_cancel_never_masks_cancellation_with_tempdir_permission_error(monkeypatch):
    import tempfile
    from src.providers.curl_transport import CurlHttpTransport

    seen_kwargs = []
    real_tempdir = tempfile.TemporaryDirectory

    class CheckingTempDir:
        def __init__(self, *args, **kwargs):
            seen_kwargs.append(kwargs)
            self._inner = real_tempdir(*args, **kwargs)

        def __enter__(self):
            return self._inner.__enter__()

        def __exit__(self, exc_type, exc, tb):
            return self._inner.__exit__(exc_type, exc, tb)

    monkeypatch.setattr(tempfile, 'TemporaryDirectory', CheckingTempDir)
    cancel = Event()
    cancel.set()
    transport = CurlHttpTransport()
    with pytest.raises(CancellationRequested):
        transport.request(url='https://example.invalid/responses', method='POST', body=b'{}', cancel_event=cancel)
    assert seen_kwargs and seen_kwargs[0].get('ignore_cleanup_errors') is True
