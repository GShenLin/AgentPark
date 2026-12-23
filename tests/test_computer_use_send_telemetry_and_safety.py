"""Zero-real-input tests for execution-scoped send telemetry, isolation, and diagnostic error safety."""
from __future__ import annotations

from contextlib import contextmanager
import json
import threading
import time
from types import SimpleNamespace

import pytest

from src.computer_use import input_send_telemetry as telemetry
from src.computer_use import windows_input
from src.computer_use.contracts import ComputerUseError
from src.computer_use.realtime import engine as engine_mod
from src.computer_use.realtime.capture import Frame, Latest
from src.computer_use.realtime.engine import ReflexEngine
from src.computer_use.realtime.engine_diagnostics import format_stall_summary
from src.computer_use.realtime.policy import Match, Tuning


WINDOW = dict(app='test', process_started='now', pid=11, id=17, title='board', is_foreground=True)


def test_unbound_record_send_calls_target_directly_and_propagates_exceptions():
    assert not hasattr(telemetry, 'input_send_diagnostics')
    assert not hasattr(windows_input, 'input_send_diagnostics')

    seen = []
    assert telemetry.record_send('key_event', lambda: (seen.append('ok'), 42)[1]) == 42
    assert seen == ['ok']

    with pytest.raises(RuntimeError, match='direct failure'):
        telemetry.record_send('key_event', lambda: (_ for _ in ()).throw(RuntimeError('direct failure')))


def test_execution_recorder_keeps_exact_counts_beyond_256_and_never_stores_key_values(monkeypatch):
    fail_once = {'done': False}

    def fake_key_event(vk, scan, flags):
        if not fail_once['done']:
            fail_once['done'] = True
            raise RuntimeError('Windows rejected input (check target elevation and desktop access).')

    fake_native = SimpleNamespace(
        send_key_event=fake_key_event,
        send_mouse_event=lambda flags, data: None,
        send_move_relative=lambda dx, dy: None,
        send_move_cursor=lambda x, y: None,
    )
    monkeypatch.setattr(windows_input, '_native_input', lambda: fake_native)

    recorder = telemetry.InputSendRecorder()
    with telemetry.bind_send_recorder(recorder):
        with pytest.raises(ComputerUseError, match='Windows rejected input'):
            windows_input.key_event(vk=0x57, scan=0x11, flags=0)
        for _ in range(290):
            windows_input.move_relative(5, -3)

    snap = recorder.snapshot()
    assert snap['count'] == 291
    assert snap['failed_count'] == 1
    assert snap['last_kind'] == 'move_relative'
    assert 'diagnostics_error' not in snap
    serialized = json.dumps(snap)
    assert '0x57' not in serialized and '87' not in serialized


def test_execution_recorders_isolate_concurrent_threads_and_nested_contexts():
    rec_a = telemetry.InputSendRecorder()
    rec_b = telemetry.InputSendRecorder()
    barrier = threading.Barrier(2)

    def run_a():
        with telemetry.bind_send_recorder(rec_a):
            barrier.wait(timeout=2.0)
            with pytest.raises(RuntimeError):
                telemetry.record_send('key_event', lambda: (_ for _ in ()).throw(RuntimeError('boom')))
            for _ in range(5):
                telemetry.record_send('key_event', lambda: None)

    def run_b():
        with telemetry.bind_send_recorder(rec_b):
            barrier.wait(timeout=2.0)
            for _ in range(3):
                telemetry.record_send('move_relative', lambda: None)

    ta = threading.Thread(target=run_a)
    tb = threading.Thread(target=run_b)
    ta.start()
    tb.start()
    ta.join(timeout=2.0)
    tb.join(timeout=2.0)

    snap_a, snap_b = rec_a.snapshot(), rec_b.snapshot()
    assert snap_a['count'] == 6 and snap_a['failed_count'] == 1 and snap_a['last_kind'] == 'key_event'
    assert snap_b['count'] == 3 and snap_b['failed_count'] == 0 and snap_b['last_kind'] == 'move_relative'


def test_recorder_error_is_exposed_as_diagnostics_error_without_masking_input_failure():
    class _BrokenRecorder(telemetry.InputSendRecorder):
        def end(self, kind: str, duration_ms: float, ok: bool) -> None:
            raise ValueError('telemetry end crash')

    recorder = _BrokenRecorder()
    with telemetry.bind_send_recorder(recorder):
        with pytest.raises(ComputerUseError, match='real send failure'):
            telemetry.record_send('key_event', lambda: (_ for _ in ()).throw(ComputerUseError('real send failure')))

    snap = recorder.snapshot()
    assert snap['in_flight_kind'] is None
    assert snap['diagnostics_error'] == 'ValueError: telemetry end crash'
    summary = format_stall_summary({
        'capture': {'captured': 1, 'stale_frames': 0, 'last_frame_age_ms': 1.0},
        'controls': {'probes': 1, 'probe_skips': 0, 'last_probe_age_ms': 1.0, 'probe_in_flight_ms': 0.0, 'max_probe_ms': 1.0},
        'perception': {'evaluated': 1, 'expired_evaluations': 0, 'last_eval_age_ms': 1.0, 'detect_in_flight_ms': 0.0, 'max_detect_ms': 1.0},
        'dispatch': {'ticks': 1, 'slow_ticks': 0, 'last_tick_ms': 1.0, 'max_tick_ms': 1.0, 'max_check_ms': 1.0},
        'input_send': snap,
    })
    assert 'diag_err=ValueError: telemetry end crash' in summary


def test_engine_isolates_executions_beyond_256_and_preserves_watchdog_on_diagnostic_failure(monkeypatch):
    class _FakeInputs:
        def __init__(self, window, monitor, *, verified_root=None):
            self.origin = time.perf_counter()

        @contextmanager
        def recording(self):
            self.origin = time.perf_counter()
            yield self

        def snapshot(self, *, live=False):
            return time.perf_counter(), {'player_available': True, 'held': {'player': [], 'agent': []}, 'events': []}

        def receipt(self):
            return {'input_events': [], 'input_events_truncated': False, 'controls': {}}

    class _IdleStream:
        frames = Latest[Frame]()
        total = stale_frames = 0
        latest = None
        max_delay = max_delivery_gap = 0.0

        @contextmanager
        def run(self, token):
            yield self

    class _Sched:
        def __init__(self, on_tick):
            self._on_tick = on_tick
            self.released = self.finished = False
            self.held = True
            self.stop_reason = self.next_deadline = None

        def tick(self, *_args):
            self._on_tick()

        def release(self):
            self.released, self.held = True, False

        def stats(self):
            return {'held': self.held}

    monkeypatch.setattr(engine_mod, 'ActionInputs', _FakeInputs)
    monkeypatch.setattr(
        windows_input,
        '_native_input',
        lambda: SimpleNamespace(
            send_key_event=lambda *a: None,
            send_mouse_event=lambda *a: None,
            send_move_relative=lambda *a: None,
            send_move_cursor=lambda *a: None,
        ),
    )

    real_perf, offset = time.perf_counter, {'sec': 0.0}
    monkeypatch.setattr(engine_mod, 'perf_counter', lambda: real_perf() + offset['sec'])
    device = SimpleNamespace(verified_root=(1, 2), check=lambda: None)
    detector = SimpleNamespace(detect=lambda px: (Match(0.99, 8, 8, 1.0, 0.99), px))

    # Execution 1: 1 failure + 290 sends (>256) recorded accurately on engine1 only.
    sent_flag = {'done': False}

    def tick_run1():
        if not sent_flag['done']:
            sent_flag['done'] = True
            with pytest.raises(RuntimeError):
                telemetry.record_send('key_event', lambda: (_ for _ in ()).throw(RuntimeError('rejected')))
            for _ in range(290):
                windows_input.move_relative(1, 0)
            offset['sec'] += 0.2

    engine1 = ReflexEngine(0.1, Tuning(), None)
    sched1 = _Sched(tick_run1)
    engine1.execute(WINDOW, None, device, _IdleStream(), detector, None, lambda _i, _o: sched1)
    send1 = engine1.diagnostics()['input_send']
    assert send1['count'] == 291 and send1['failed_count'] == 1

    # Execution 2: isolated clean counts, and a broken diagnostics snapshot must NOT mask 2s watchdog.
    offset['sec'] = 0.0
    engine2 = ReflexEngine(10.0, Tuning(), None)
    sched2 = _Sched(lambda: offset.__setitem__('sec', 2.05))
    monkeypatch.setattr(engine2._diag, 'snapshot', lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError('diag crash')))

    with pytest.raises(ComputerUseError) as exc_info:
        engine2.execute(WINDOW, None, device, _IdleStream(), detector, None, lambda _i, _o: sched2)

    msg = str(exc_info.value)
    assert msg.startswith('No fresh evaluation for two seconds; session stopped.')
    assert 'diagnostics_error=RuntimeError: diag crash' in msg
    assert sched2.released is True
    assert engine2.diagnostics() == {'diagnostics_error': 'RuntimeError: diag crash'}
    assert engine2._diag.send_recorder.snapshot()['count'] == 0
