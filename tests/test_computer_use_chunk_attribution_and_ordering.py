"""Offline regression tests for cross-generation reflex attribution, chunk identity, residual waits, and arrival ordering."""
from __future__ import annotations

from dataclasses import replace
from threading import Condition
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.decision_timing import build_subsequent_timing
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction, CombatReflex
from src.computer_use.realtime.color_cues import CueEdge
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.gauge import GaugeReading
from src.computer_use.realtime.move_clock import GuardPlan
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.visual_events import ConfirmedStateChange
from tests.test_computer_use_live_cadence import RULES, gauge_entry, scheduler_fixture

CONTROLS = ['w', 'a', 's', 'd', 'space', 'ctrl', 'shift', 'mouse_left', 'mouse_right']
GUARD = GuardPlan(control='mouse_right', hold_ms=200, earliest_ms=220, latest_ms=60, interrupt=True)


def _chunk(*steps: tuple[str, int, int]) -> ActionChunk:
    return ActionChunk(steps=[ChunkAction(control=k, at_ms=at, duration_ms=dur) for k, at, dur in steps])


def _sig(seq: int, t: float, gen: int, *, status_revision: int = 0, cue_edges=(),
         gauge=None, threat_flash: bool = False) -> Signal:
    return Signal(
        revision=1, seq=seq, captured=t, arrived=t, since=1.0, streak=2,
        match=DriveMatch(
            score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen, offset=None,
            status_revision=status_revision, cue_edges=cue_edges, gauge=gauge, threat_flash=threat_flash,
        ),
        controls=(),
    )


class _Harness:
    def __init__(self) -> None:
        self.writer, self.edges, _ = scheduler_fixture()
        self.writer.scope = NS(max_ms=None, area=Box(x=0, y=0, width=128, height=72), controls=CONTROLS)
        self.ep = Episode((128, 72), None, (), frozenset(), CONTROLS)
        self.ep.short.standby_guard = GUARD
        self.writer.short = self.ep.short
        self.writer.origin = 0.0
        self.now_ms = 0
        self.writer.clock = lambda: self.now_ms / 1000.0
        self.writer.feedback.clock = self.writer.clock
        self.engine = NS(condition=Condition())
        self.gen = 0

    def policy(self, drive: Drive, source: int, *, observed_ms: int | None = None, gen: int | None = None) -> None:
        self.gen = self.gen + 1 if gen is None else gen
        obs = source if observed_ms is None else observed_ms
        self.ep.short.publish(self.gen, None, guard=GUARD, captured_ms=obs)
        self.writer.pending = (self.gen, drive)
        self.writer.pending_source = (source, True)
        self.writer.pending_observed_ms = obs

    def tick(self, ms: int, *, frame: int | None = None, status: int = 0, cue: bool = False,
             gauge=None, threat: bool = False) -> Signal:
        self.now_ms = ms
        sig = _sig(
            ms if frame is None else frame, ms / 1000.0, self.gen,
            status_revision=status, cue_edges=(CueEdge(0),) if cue else (),
            gauge=gauge, threat_flash=threat,
        )
        with self.engine.condition:
            self.writer.tick(sig, 1, Tuning(), lambda: False)
        return sig

    def hit(self, confirmed_ms: int, *, frame: int | None = None, gen: int | None = None,
            onset_frame: int | None = None, onset_ms: int | None = None, notice_ms: int | None = None) -> None:
        seq = confirmed_ms if frame is None else frame
        policy = self.gen if gen is None else gen
        at_ms = confirmed_ms - 20 if onset_ms is None else onset_ms
        self.now_ms = confirmed_ms if notice_ms is None else notice_ms
        loss = Loss(seq - 1 if onset_frame is None else onset_frame, at_ms, confirmed_ms, 0.55, 0.4625)
        with self.engine.condition:
            self.ep._on_confirmed_loss(loss, _sig(seq, confirmed_ms / 1000.0, policy), policy, self.writer, self.engine)

    def downs(self) -> list[str]:
        return [e[0] for e in self.edges if len(e) == 2 and e[1] is True]

    def timing(self) -> dict:
        return self.writer.state_snapshot()['policy_timing']

    def adjacent(self, next_capture_ms: int) -> dict | None:
        item = dict(self.ep.short.receipts[self.gen].report(), policy=self.gen, decision=self.gen, subsequent_effect='view_only')
        return build_subsequent_timing(
            item, {self.gen + 1: dict(decision=self.gen + 1, dispatch=dict(observed_ms=next_capture_ms))}, set(),
        )


@pytest.mark.parametrize('mode', ['hit', 'threat'])
@pytest.mark.parametrize('own_mode', ['skipped', 'later'])
def test_eventless_prior_reflex_presses_stay_attributed_to_prior_generation(mode: str, own_mode: str):
    """P1 hit_reflex/threat_reflex second beat during P2 reports under prior_reflex_presses without losing physical edges."""
    h = _Harness()
    two_beat = _chunk(('a', 0, 80), ('d', 150, 80))
    if mode == 'hit':
        h.writer.reactions.config = CombatReflex(on_hit='chunk', hit_chunk=two_beat)
    else:
        h.writer.reactions.config = CombatReflex(on_threat_flash=two_beat)

    h.policy(Drive(view='pan', keys=[]), source=100)
    h.tick(200)
    status = 1 if mode == 'hit' else 0
    h.tick(250, status=status, threat=(mode == 'threat'))
    assert h.downs() == ['a']

    h.hit(310)
    h.policy(
        Drive(view='pan', keys=[], chunk=_chunk(('space', 0, 70)), chunk_requires_unchanged=(own_mode == 'skipped')),
        source=260,
    )
    h.tick(350, status=status)
    h.tick(420, status=status)  # P1 second beat ('d') fires during P2!
    if own_mode == 'later':
        h.tick(502, status=status)  # P2 own chunk presses after P1 reflex finishes.

    s = h.timing()
    receipt = h.ep.short.receipts[2].report()
    assert receipt['first_edge_ms'] == 420
    assert s['prior_reflex_presses'] == {'d': 1}
    if own_mode == 'skipped':
        assert h.downs() == ['a', 'd']
        assert 'first_press_ms' not in s
        assert s['chunk_outcome'] == 'skipped_state_changed'
        assert h.adjacent(470)['new_input_before_capture'] is False
    else:
        assert h.downs() == ['a', 'd', 'space']
        assert s['first_press_ms'] == 502 and s['first_press_control'] == 'space'
        assert s['first_press_by_control'] == {'space': 502}
        assert h.adjacent(470)['new_input_before_capture'] is False
        assert h.adjacent(510)['new_input_before_capture'] is True


def test_same_generation_eventless_reflex_and_shared_keys_remain_attributed_to_current_policy():
    h = _Harness()
    h.writer.reactions.config = CombatReflex(on_threat_flash=_chunk(('a', 0, 80), ('d', 150, 80)))
    h.policy(Drive(view='pan', keys=[]), source=100)
    h.tick(200)
    h.tick(250, threat=True)
    # Same-generation threat_reflex belongs to P1 itself.
    s1 = h.timing()
    assert s1['first_press_ms'] == 250 and s1['first_press_origin'] == 'reflex:threat_reflex'
    assert 'prior_reflex_presses' not in s1

    # P2 explicitly requests keys=['d'] while P1's second beat also wants 'd' -> shared key counts for P2!
    h.policy(Drive(view='pan', keys=['d']), source=260)
    h.tick(350)
    h.tick(420)
    s2 = h.timing()
    assert s2['first_press_ms'] == 350 and s2['first_press_control'] == 'd' and s2['first_press_origin'] == 'keys'


@pytest.mark.parametrize('same_key', [False, True])
@pytest.mark.parametrize('dep', [False, True])
def test_on_gauge_replacement_never_marks_original_skipped_or_unstarted_chunk_as_started(same_key: bool, dep: bool):
    h = _Harness()
    h.policy(Drive(view='pan', keys=[]), source=100)
    h.tick(200)
    h.hit(310)
    key = 'mouse_left' if same_key else 'space'
    h.policy(
        Drive(view='pan', keys=[], chunk=_chunk((key, 400, 90)), chunk_requires_unchanged=dep, on_gauge=gauge_entry().on_gauge),
        source=260,
    )
    h.tick(350)
    h.tick(410, gauge=GaugeReading(0.93, True, 0.39))
    h.tick(580)
    s = h.timing()
    assert h.downs() == ['mouse_left', 'a']
    assert 'first_chunk_press_ms' not in s
    assert s['chunk_outcome'] != 'started'
    if dep:
        assert s['chunk_outcome'] == 'skipped_state_changed'
        assert 'skipped_chunk' in s
    else:
        assert s['chunk_outcome'] == 'gauge'
    assert s['first_press_ms'] == 410 and s['first_press_control'] == 'mouse_left'


@pytest.mark.parametrize(
    'sample_at_480, expected_delay_ms, expected_start_ms',
    [
        (True, 130, 480),   # Cue ends at exact 250 + 150 + 80 = 480ms (recovery=0) -> admitted on 480ms tick
        (False, 140, 490),  # Only skipping the 480ms tick defers admission/press to the next 490ms tick
    ],
)
def test_admitted_but_resource_blocked_waiting_chunk_reports_no_press_while_preserving_admission(
    sample_at_480: bool, expected_delay_ms: int, expected_start_ms: int,
):
    cues = [dict(RULES[0], hold_ms=80, follow_up=[dict(control='d', at_ms=150, duration_ms=80)])]
    for blocked in (False, True):
        h = _Harness()
        timed_edges: list[tuple[int, str, bool]] = []
        orig_edge = h.writer.device.reflex_edge

        def _capture(key: str, down: bool, _orig=orig_edge, _log=timed_edges, _h=h):
            _log.append((_h.now_ms, key, down))
            return _orig(key, down)

        h.writer.device.reflex_edge = _capture
        h.policy(Drive(view='pan', keys=[], cues=cues), source=100)
        h.tick(200)
        h.tick(250, cue=True)
        active = h.writer.chunks.reflex
        assert active is not None and active.action_end == active.recovery_end == 0.48
        h.policy(Drive(view='pan', keys=[], cues=cues, chunk=_chunk(('space', 0, 70)), chunk_requires_unchanged=True), source=260)
        h.tick(350)
        h.tick(420)
        wait_at_470 = None
        for ms in range(460, 621, 10):
            if not sample_at_480 and ms == 480:
                continue
            if blocked:
                h.ep.short.state_reading = (h.writer.control_epoch, ms / 1000.0, frozenset({'space'}))
            h.tick(ms)
            if ms == 470:
                wait_at_470 = dict(h.writer.state_snapshot()['chunk_waits'][-1])
        s = h.timing()
        waits = h.writer.state_snapshot()['chunk_waits']
        assert wait_at_470 is not None and wait_at_470['state'] == 'waiting' and wait_at_470['delay_ms'] == 120
        assert waits[-1]['state'] == 'started' and waits[-1]['delay_ms'] == expected_delay_ms
        assert s['prior_reflex_presses'] == {'d': 1}
        expected_edges = [(250, 'a', True), (350, 'a', False), (420, 'd', True), (expected_start_ms, 'd', False)]
        if blocked:
            assert h.downs() == ['a', 'd']
            assert timed_edges == expected_edges
            assert waits[-1]['presses'] == {}
            assert 'first_chunk_press_ms' not in s
            assert s['chunk_outcome'] == 'no_press'
        else:
            assert h.downs() == ['a', 'd', 'space']
            assert timed_edges == expected_edges + [(expected_start_ms, 'space', True), (expected_start_ms + 70, 'space', False)]
            assert waits[-1]['presses'] == {'space': 1}
            assert s['first_chunk_press_ms'] == expected_start_ms and s['chunk_outcome'] == 'started'
        h.writer.release()


@pytest.mark.parametrize(
    'kwargs, expected_when_skipped',
    [
        (dict(keys=['w'], keys_ms=70), 290),
        (dict(keys=['w'], keys_ms=1170), 1390),
        (dict(keys=['w'], keys_ms=1170, review_ms=420), 420),
        (dict(yaw=200, pan_ms=1170), 1390),
        (dict(yaw=200, pan_ms=170), 390),
        (dict(), 0),
    ],
)
def test_skipped_chunk_uses_remaining_effective_drive_review_delay_without_touching_guards(kwargs: dict, expected_when_skipped: int):
    delayed = _chunk(('space', 400, 90))
    for changed in (True, False):
        h = _Harness()
        h.policy(Drive(view='pan', keys=[]), source=100)
        h.tick(200)
        if changed:
            h.hit(310)
        h.policy(Drive(view='pan', keys=kwargs.get('keys', []), chunk=delayed, chunk_requires_unchanged=True,
                       **{k: v for k, v in kwargs.items() if k != 'keys'}), source=260)
        h.tick(350)
        expected = expected_when_skipped if changed else h.writer.drive.review_delay_ms
        if expected > 0:
            assert h.writer.awaiting_feedback_frame((350 + expected - 10) / 1000.0) is True
        assert h.writer.awaiting_feedback_frame((350 + expected + 10) / 1000.0) is False
        assert h.ep.short.guard == GUARD


def test_arrival_order_distinguishes_received_ms_from_confirmed_ms_across_same_ms_and_late_boundaries():
    # 1) Same confirmed F310 (310ms), arriving at 325ms (before activation) vs 380ms (after activation & press at 350ms).
    h_early = _Harness()
    h_early.policy(Drive(view='pan', keys=[]), source=100)
    h_early.tick(200)
    h_early.hit(310, frame=310, notice_ms=325)
    h_early.policy(Drive(view='pan', keys=[], chunk=_chunk(('space', 0, 70))), source=260)
    h_early.tick(350)
    s_early = h_early.timing()

    h_late = _Harness()
    h_late.policy(Drive(view='pan', keys=[]), source=100)
    h_late.tick(200)
    h_late.policy(Drive(view='pan', keys=[], chunk=_chunk(('space', 0, 70))), source=260)
    h_late.tick(350)
    h_late.hit(310, frame=310, gen=1, notice_ms=380)
    s_late = h_late.timing()

    assert s_early['confirmed_changes'][0]['confirmed_ms'] == 310
    assert s_early['confirmed_changes'][0]['received_ms'] == 325
    assert s_early['confirmed_changes'][0]['phase'] == 'before_activation'
    assert s_early['changed_before_activation'] is True and s_early['changed_before_chunk_press'] is True

    assert s_late['confirmed_changes'][0]['confirmed_ms'] == 310
    assert s_late['confirmed_changes'][0]['received_ms'] == 380
    assert s_late['confirmed_changes'][0]['phase'] == 'after_first_press'
    assert s_late['changed_before_activation'] is False
    assert s_late['changed_before_first_press'] is False
    assert s_late['changed_before_chunk_press'] is False

    # 2) Same-ms boundary (350ms): before activation, after activation before press, and after press.
    h_same_before = _Harness()
    h_same_before.policy(Drive(view='pan', keys=[]), source=100)
    h_same_before.tick(200)
    h_same_before.hit(310, frame=310, notice_ms=350)
    h_same_before.policy(Drive(view='pan', keys=[], chunk=_chunk(('space', 0, 70)), chunk_requires_unchanged=True), source=260)
    h_same_before.tick(350)
    assert h_same_before.downs() == []
    assert h_same_before.timing()['confirmed_changes'][0]['phase'] == 'before_activation'
    assert h_same_before.timing()['confirmed_changes'][0]['received_ms'] == 350

    h_same_between = _Harness()
    h_same_between.policy(Drive(view='pan', keys=[]), source=100)
    h_same_between.tick(200)
    h_same_between.policy(Drive(view='pan', keys=[], chunk=_chunk(('space', 400, 90)), chunk_requires_unchanged=True), source=260)
    h_same_between.tick(350)
    h_same_between.hit(310, frame=310, gen=1, notice_ms=350)
    h_same_between.tick(760)
    assert h_same_between.downs() == []
    assert h_same_between.timing()['confirmed_changes'][0]['phase'] == 'before_first_press'
    assert h_same_between.timing()['changed_before_activation'] is False
    assert h_same_between.timing()['changed_before_first_press'] is True

    h_same_after = _Harness()
    h_same_after.policy(Drive(view='pan', keys=[]), source=100)
    h_same_after.tick(200)
    h_same_after.policy(Drive(view='pan', keys=[], chunk=_chunk(('space', 0, 70)), chunk_requires_unchanged=True), source=260)
    h_same_after.tick(350)
    h_same_after.hit(310, frame=310, gen=1, notice_ms=350)
    assert h_same_after.downs() == ['space']  # Never retroactively cancels an already-dispatched press.
    assert h_same_after.timing()['confirmed_changes'][0]['phase'] == 'after_first_press'
    assert h_same_after.timing()['changed_before_first_press'] is False

    # 3) Direct historical state_change without received_ms does not fabricate received_ms.
    h_hist = _Harness()
    h_hist.policy(Drive(view='pan', keys=[]), source=100)
    h_hist.tick(200)
    h_hist.writer.visual.record_state_change(
        ConfirmedStateChange(kind='damage', frame=310, policy=1, onset_frame=309, onset_ms=290, confirmed_ms=310)
    )
    h_hist.policy(Drive(view='pan', keys=[], chunk=_chunk(('space', 0, 70))), source=260)
    h_hist.tick(350)
    hist_row = h_hist.timing()['confirmed_changes'][0]
    assert hist_row['confirmed_ms'] == 310
    assert 'received_ms' not in hist_row
    assert hist_row['phase'] == 'before_activation'
