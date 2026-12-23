"""Offline regressions for cancelling unstarted after_clear follow-ups on exact parent transfer."""
from __future__ import annotations

from contextlib import ExitStack
import json
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.frame_trace import EpisodeFrameTraceRecorder
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.realtime.color_cues import ColorCue, CueEdge
from src.computer_use.realtime.cooperation import CooperativePlay
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.drive_dispatch import end_hold
from src.computer_use.realtime.horizon_contracts import WRITER_TICK_MS
from src.computer_use.realtime.interception import Intercept
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.trajectory import Motion, Movement

_REGION = Box(x=0, y=0, width=24, height=24)
_PAUSE = ColorCue(region=_REGION, hue=40, rise=0.2, control='k', hold_ms=60)
_CONTROLS = ('w', 'a', 's', 'd', 'q', 'e', 'f', 'k', 'mouse_left', 'mouse_right')


class _Harness:
    def __init__(self, tmp_path):
        self.now = 1000
        self.held: set[str] = set()
        self.physical: list[tuple[int, str, bool]] = []
        self.transfers: list[tuple[int, str]] = []
        self.device = NS(
            verify_reflex=lambda key, *args: key not in self.held,
            check=lambda: None,
            relative=lambda dx, dy: None,
            reflex_edge=lambda key, down: self.physical.append((self.now, key, down)),
            relinquish_reflex=lambda key: self.transfers.append((self.now, key)),
        )
        self.inputs = NS(
            dispatched=lambda *args: None,
            relinquish=lambda *args: None,
            player=NS(shared_state=lambda: (0, frozenset(self.held))),
        )
        self.scope = NS(max_ms=None, area=Box(x=0, y=0, width=1280, height=720), controls=list(_CONTROLS))
        self.episode = Episode((1280, 720), None, (), frozenset(), set(_CONTROLS))
        self.trace = EpisodeFrameTraceRecorder(tmp_path, label='followup_transfer', viewport=(1280, 720))
        try:
            self.episode.attach_trace(self.trace)
            self.short = self.episode.short
            self.writer = DriveScheduler(
                self.device, self.inputs, 0.0, self.scope,
                clock=lambda: self.now / 1000.0, short=self.short,
            )
            if self.writer.partner is None:
                self.writer.partner = CooperativePlay(self.inputs, _CONTROLS)
            self.generation = 1
        except BaseException:
            self.trace.close(reason='init_error')
            raise

    def close(self) -> dict:
        stats = self.trace.close(reason='test')
        write_errors = stats.get('counts', {}).get('write_errors', 0)
        if stats.get('status') != 'closed' or write_errors or stats.get('last_error') is not None:
            raise AssertionError(
                f"Trace close failed for {stats.get('dir')}: status={stats.get('status')!r}, "
                f"write_errors={write_errors}, last_error={stats.get('last_error')!r}"
            )
        return stats

    def __enter__(self) -> _Harness:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def tick(self, ms: int, *, seq: int | None = None, cue: int | None = None):
        self.now = ms
        edge = (CueEdge(cue),) if cue is not None else ()
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0,
                           generation=self.generation, offset=None, cue_edges=edge)
        sig = Signal(revision=1, seq=ms if seq is None else seq, captured=ms / 1000.0,
                     arrived=ms / 1000.0, since=1.0, streak=2, match=match, controls=())
        self.writer.tick(sig, 1, Tuning(), lambda: False)
        assert self.writer.stop_reason is None

    def observe(self, ms: int, x: float | None = None, *, frame: int | None = None, track_id: int = 1):
        groups = () if x is None else (Movement(track_id, ms - 950, x, 0.5, 1.0, 0.0, 8, 1.0),)
        sample = NS(frame=ms if frame is None else frame, ms=ms, policy=self.generation,
                    loss=None, level=1.0, motion=Motion((0.0, 0.0, 1.0), groups))
        self.short.observe_motion(sample, ms / 1000.0, self.writer.control_epoch, metered=True)

    def input_rows(self) -> list[dict]:
        self.close()
        assert self.trace.dir is not None
        lines = (self.trace.dir / 'inputs.jsonl').read_text(encoding='utf8').splitlines()
        return [json.loads(line) for line in lines if line.strip()]


@pytest.fixture
def make_harness(tmp_path):
    with ExitStack() as stack:
        def factory(subdir: str | None = None) -> _Harness:
            return stack.enter_context(_Harness(tmp_path if subdir is None else tmp_path / subdir))

        yield factory


def _run_queued(make_harness, *, source: str, when: int | None, delay: int = 0):
    h = make_harness()
    key = 'mouse_left' if source in ('mouse', 'button') else 'q'
    keys = [] if source in ('button', 'released') else [key]
    original = 'f' if source == 'unrelated' else key
    drive = Drive(
        view='pan', keys=keys, cues=[_PAUSE],
        button=key if source == 'button' else None, hold_ms=240, interval_ms=500,
    )
    drive.authorize(h.scope)
    plan = Intercept(
        x=0.5, y=0.5, radius=0.1, lead_ms=250,
        response=dict(steps=[dict(control=original, duration_ms=80)], preempt_movement=source == 'preempt'),
        after_clear=dict(steps=[dict(control='e', at_ms=delay, duration_ms=80)]),
    )
    h.short.publish(1, None, intercept=plan, captured_ms=990)
    h.writer.pending = (1, drive)
    h.tick(1000, cue=0)
    h.observe(1000, 0.18)
    h.observe(1050, 0.23)
    for ms in (1070, 1110, 1160):
        if ms == when:
            h.held.add(key)
        h.tick(ms)
    h.observe(1170)
    h.tick(1180)
    h.observe(1210)
    for ms in (1220, 1240, 1280, 1305, 1365):
        if ms == when:
            h.held.add(key)
        h.tick(ms)
    h.writer.release()
    return h, key


@pytest.mark.parametrize('source', ['shared', 'mouse', 'button', 'preempt'])
@pytest.mark.parametrize('when,delay', [(1220, 0), (1240, 50)])
def test_parent_transfer_before_first_press_cancels_exact_after_clear(make_harness, source, when, delay):
    h, key = _run_queued(make_harness, source=source, when=when, delay=delay)

    assert h.transfers == [(when, key)]
    assert not any(ev == (when, key, False) for ev in h.physical)
    assert [ev for ev in h.physical if ev[1] == 'e'] == []
    assert h.writer.pulses == int(source == 'button')

    parent, followup = h.short.history[0], h.short.history[1]
    assert parent['reason'] == 'intercept'
    assert parent['yielded'] == {key: 'transferred_to_player'}
    assert followup['reason'] == 'after_clear'
    assert followup['state'] == 'cancelled'
    assert followup['blocked_by'] == 'transferred_to_player'
    assert followup['blocked_by_frame'] == parent['frame']
    assert followup['presses'] == {}
    assert 'shared_presses' not in followup
    assert 'first_press_delay_ms' not in followup

    before = h.writer.trials_at(1500, through_ms=when - 1)
    at = h.writer.trials_at(1500, through_ms=when)
    assert before[0].get('yielded') is None
    assert at[0]['yielded'] == {key: 'transferred_to_player'}
    assert at[1]['state'] == 'cancelled'
    assert at[1]['blocked_by'] == 'transferred_to_player'
    # Snapshots must contain only JSON-serializable, non-nested scalar/copy fields.
    json.dumps(list(at))


@pytest.mark.parametrize(
    'source,when,delay,expected_after',
    [
        ('shared', None, 0, [(1220, 'e', True), (1305, 'e', False)]),
        ('shared', 1240, 0, [(1220, 'e', True), (1305, 'e', False)]),
        ('unrelated', 1220, 0, [(1220, 'e', True), (1305, 'e', False)]),
        ('unrelated', 1240, 50, [(1280, 'e', True), (1365, 'e', False)]),
        ('released', 1220, 0, [(1220, 'e', True), (1305, 'e', False)]),
    ],
)
def test_unrelated_released_or_already_pressed_after_clear_stays_eligible(
    make_harness, source, when, delay, expected_after
):
    h, _ = _run_queued(make_harness, source=source, when=when, delay=delay)
    assert [ev for ev in h.physical if ev[1] == 'e'] == expected_after
    followup = h.short.history[1]
    assert followup['reason'] == 'after_clear'
    assert followup['presses'] == {'e': 1}
    assert followup['state'] == 'finished'


def _prime_after_clear(h: _Harness, drive: Drive, plan: Intercept) -> None:
    drive.authorize(h.scope)
    h.short.publish(1, None, intercept=plan, captured_ms=990)
    h.writer.pending = (1, drive)
    h.tick(1000, cue=0)
    h.observe(1000, 0.18)
    h.observe(1050, 0.23)
    h.tick(1070)
    h.tick(1160)
    h.observe(1170)
    h.tick(1180)
    h.observe(1210)


@pytest.mark.parametrize('mode', ['one', 'chord', 'two'])
@pytest.mark.parametrize('participating', [True, False])
def test_mixed_button_pulse_preserved_and_origin_restored_when_followup_cancelled(
    make_harness, mode, participating
):
    h = make_harness()
    drive = Drive(view='pan', keys=['q'], button='mouse_right', interval_ms=140, hold_ms=60, cues=[_PAUSE])
    steps = [dict(control='mouse_right', duration_ms=60)]
    if mode != 'one':
        steps.append(dict(control='e', duration_ms=60, at_ms=40 if mode == 'two' else 0))
    plan = Intercept(
        x=0.5, y=0.5, radius=0.1, lead_ms=250,
        response=dict(steps=[dict(control='q' if participating else 'f', duration_ms=80)], preempt_movement=False),
        after_clear=dict(steps=steps, preempt_movement=False),
    )
    _prime_after_clear(h, drive, plan)
    for ms in (1220, 1240, 1270, 1300, 1340):
        if ms == 1220:
            h.held.add('q')
        h.tick(ms)
    h.writer.release()

    assert h.writer.pulses == 2
    assert h.transfers == [(1220, 'q')]
    assert [ev for ev in h.physical if ev[1] == 'mouse_right'] == [
        (1070, 'mouse_right', True), (1160, 'mouse_right', False),
        (1220, 'mouse_right', True), (1300, 'mouse_right', False),
    ]
    second_edges = [(e.origin, e.prediction_frame) for e in h.episode.edges if e.key == 'mouse_right' and e.ms >= 1220]
    second_rows = [r for r in h.input_rows() if r['key'] == 'mouse_right' and r['ms'] >= 1220]
    followup = h.short.history[1]

    if participating:
        assert [ev for ev in h.physical if ev[1] == 'e'] == []
        assert second_edges == [('button', None), ('button', None)]
        assert all(r['origin'] == 'button' and r['trial'] is None for r in second_rows)
        assert followup['state'] == 'cancelled'
        assert followup['blocked_by'] == 'transferred_to_player'
        assert followup['presses'] == {}
        assert 'shared_presses' not in followup
        assert 'first_press_delay_ms' not in followup
    else:
        expected_e = [] if mode == 'one' else (
            [(1220, 'e', True), (1300, 'e', False)] if mode == 'chord' else [(1270, 'e', True), (1340, 'e', False)]
        )
        assert [ev for ev in h.physical if ev[1] == 'e'] == expected_e
        assert second_edges == [('shared', None), ('shared', None)]
        assert followup['shared_presses'] == {'mouse_right': 1}


def test_mixed_policy_key_origin_restored_when_followup_cancelled(make_harness):
    h = make_harness()
    drive = Drive(view='pan', keys=['q'], cues=[_PAUSE])
    plan = Intercept(
        x=0.5, y=0.5, radius=0.1, lead_ms=250,
        response=dict(steps=[dict(control='q', duration_ms=80)], preempt_movement=False),
        after_clear=dict(steps=[dict(control='w', duration_ms=60), dict(control='e', duration_ms=60)],
                         preempt_movement=False),
    )
    _prime_after_clear(h, drive, plan)
    # Policy now also requests 'w' alongside held 'q'; player takes over 'q' at 1220.
    h.writer.drive = Drive(view='pan', keys=['q', 'w'], cues=[_PAUSE])
    h.writer.drive.authorize(h.scope)
    h.held.add('q')
    h.tick(1220)
    h.tick(1300)
    h.writer.release()

    assert h.transfers == [(1220, 'q')]
    assert [ev for ev in h.physical if ev[1] == 'e'] == []
    assert [ev for ev in h.physical if ev[1] == 'w'] == [(1220, 'w', True), (1300, 'w', False)]
    w_edges = [(e.origin, e.prediction_frame) for e in h.episode.edges if e.key == 'w']
    assert w_edges == [('keys', None), ('keys', None)]
    assert h.short.history[1]['state'] == 'cancelled'
    assert 'shared_presses' not in h.short.history[1]


def test_cadence_8ms_ticks_cancel_unstarted_and_preserve_started_followup(make_harness):
    assert WRITER_TICK_MS == 8

    def run(when: int | None, delay: int) -> list[tuple[int, str, bool]]:
        h = make_harness(f'c_{when}_{delay}')
        drive = Drive(view='pan', keys=['q'], cues=[_PAUSE])
        drive.authorize(h.scope)
        plan = Intercept(
            x=0.5, y=0.5, radius=0.1, lead_ms=250,
            response=dict(steps=[dict(control='q', duration_ms=80)], preempt_movement=False),
            after_clear=dict(steps=[dict(control='e', at_ms=delay, duration_ms=80)], preempt_movement=False),
        )
        h.short.publish(1, None, intercept=plan, captured_ms=990)
        h.writer.pending = (1, drive)
        seq = 0
        for ms in range(1000, 1361, WRITER_TICK_MS):
            if (ms - 1000) % 16 == 0:
                seq = 1 + (ms - 1000) // 16
                x = None if ms >= 1160 else 0.092 + (ms - 1000) / 1000.0
                h.observe(ms, x, frame=seq)
            if ms == when:
                h.held.add('q')
            h.tick(ms, seq=seq, cue=0 if seq == 1 else None)
        h.writer.release()
        return [ev for ev in h.physical if ev[1] == 'e' and ev[2]]

    assert run(1176, 0) == []
    assert run(1176, 48) == []
    assert run(1200, 48) == []
    assert run(1240, 48) == [(1224, 'e', True)]
    assert run(None, 48) == [(1224, 'e', True)]


def test_earlier_intercept_transfer_does_not_cancel_later_intercept_followup(make_harness):
    h = make_harness()
    drive = Drive(view='pan', keys=['q'], cues=[_PAUSE])
    drive.authorize(h.scope)
    plan1 = Intercept(
        x=0.5, y=0.5, radius=0.1, lead_ms=250, cooldown_ms=100,
        response=dict(steps=[dict(control='q', duration_ms=80)], preempt_movement=False),
        after_clear=dict(steps=[dict(control='e', duration_ms=80)], preempt_movement=False),
    )
    h.short.publish(1, None, intercept=plan1, captured_ms=990)
    h.writer.pending = (1, drive)
    h.tick(1000, cue=0)
    h.observe(1000, 0.18)
    h.observe(1050, 0.23)
    h.tick(1070)
    h.tick(1160)
    # Policy 2 starts a brand-new intercept on 'f' while policy 1's shared 'q' hold remains down.
    h.generation = 2
    plan2 = Intercept(
        x=0.5, y=0.5, radius=0.1, lead_ms=250, cooldown_ms=100,
        response=dict(steps=[dict(control='f', duration_ms=80)], preempt_movement=False),
        after_clear=dict(steps=[dict(control='e', duration_ms=80)], preempt_movement=False),
    )
    drive2 = Drive(view='pan', keys=['q'], cues=[_PAUSE])
    drive2.authorize(h.scope)
    h.short.publish(2, None, intercept=plan2, captured_ms=1190)
    h.writer.pending = (2, drive2)
    h.tick(1200)
    h.observe(1200, 0.18, track_id=2)
    h.observe(1250, 0.23, track_id=2)
    h.tick(1270)
    h.tick(1360)
    h.observe(1370)
    h.tick(1380)
    h.observe(1410)
    # Transferring policy 1's 'q' at 1420 yields intercept #1 ONLY; intercept #2's after_clear still fires 'e'.
    h.held.add('q')
    h.tick(1420)
    h.tick(1510)
    h.writer.release()

    assert h.transfers == [(1420, 'q')]
    assert [ev for ev in h.physical if ev[1] == 'e'] == [(1420, 'e', True), (1510, 'e', False)]
    assert h.short.history[0]['yielded'] == {'q': 'transferred_to_player'}
    assert h.short.history[1].get('yielded') is None
    assert h.short.history[2]['reason'] == 'after_clear'
    assert h.short.history[2]['presses'] == {'e': 1}


def test_transfer_between_observe_and_select_cancels_after_clear_at_activation(make_harness):
    h = make_harness()
    drive = Drive(view='pan', keys=['q'], cues=[_PAUSE])
    plan = Intercept(
        x=0.5, y=0.5, radius=0.1, lead_ms=250,
        response=dict(steps=[dict(control='q', duration_ms=80)], preempt_movement=False),
        after_clear=dict(steps=[dict(control='e', duration_ms=80)], preempt_movement=False),
    )
    _prime_after_clear(h, drive, plan)
    assert h.short.pending is not None and h.short.pending.choice.reason == 'after_clear'
    # Player transfers 'q' via direct end_hold before short.select activates the queued after_clear.
    h.now = 1215
    h.held.add('q')
    end_hold(h.writer, 'q')
    h.tick(1220)
    h.tick(1305)
    h.writer.release()

    assert [ev for ev in h.physical if ev[1] == 'e'] == []
    assert h.short.history[0]['yielded'] == {'q': 'transferred_to_player'}
    assert h.short.history[1]['reason'] == 'after_clear'
    assert h.short.history[1]['state'] == 'cancelled'
    assert h.short.history[1]['blocked_by'] == 'transferred_to_player'
    assert h.short.history[1]['blocked_by_frame'] == h.short.history[0]['frame']
