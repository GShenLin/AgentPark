"""Deterministic tests for one input writer, overlapped handoffs, and late visual decisions."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.realtime.navigation import Continuation, MotionDecision, NavigationScheduler, Proposal
from src.computer_use.realtime.policy import Match, Policy, Signal, Tuning
from src.computer_use.realtime.scheduler import Scheduler


BOX = dict(x=1, y=1, width=20, height=20)
TUNING = Tuning(confirmations=1, hold_ms=120)
NAV = Continuation(anchor=BOX, controls=['w', 'a', 'space', 'move_relative'], max_ms=1300)
HOLD = dict(action='hold_key', key='w', duration_ms=600)
CUE = dict(target=BOX, search=BOX, zone=BOX, anchor=BOX, control='f', max_actions=1, tuning=TUNING)


class Harness:
    def __init__(self):
        self.now = 0.
        self.events = []
        self.journal = []
        self.reject = None
        self.fail = None
        self.cancelled = False
        self.inputs = SimpleNamespace(dispatched=lambda *args: self.journal.append(args))

    def clock(self):
        return self.now

    def verify_reflex(self, key, area, player_hold):
        return key != self.reject

    def check(self):
        pass

    def reflex_edge(self, key, down):
        self.events.append((key, down))
        if not down and key == self.fail:
            raise OSError('release failed')

    def relative(self, dx, dy):
        self.events.append((dx, dy))

    def advance(self, scheduler, ms, *, valid=True, since=0., sample_age=0., **kwargs):
        self.now = ms/1000
        signal = Signal(ms+1, self.now, self.now-sample_age, 0, Match(1., 11, 11, 1, 1),
                        dict(player_available=True), since if valid else None, int(valid), 1)
        scheduler.tick(replace(signal, **kwargs), 0, TUNING, lambda: self.cancelled)

    def navigation(self, steps=None, *, review=True):
        return NavigationScheduler(NAV.segment(steps or [HOLD]), self, self.inputs, 0., clock=self.clock, review=review)

    def approach(self, overlap=50, diagonal=None):
        policy = Policy(**CUE, approach=dict(key='w', max_ms=500, overlap_ms=overlap, diagonal=diagonal))
        return Scheduler(policy, self, self.inputs, 0., clock=self.clock)


def proposal(steps=None, start=1):
    edges = NAV.segment(steps or [HOLD], offset=600, first_step=start)
    return Proposal('append', tuple(edges), 7, 'route clear', 125)


def test_navigation_coalesces_same_direction_without_suppressing_adjacent_taps():
    h = Harness()
    s = h.navigation([HOLD, dict(HOLD, key='space', at_ms=500, duration_ms=100)])
    h.advance(s, 0)
    h.advance(s, 200)
    s.offer(proposal([HOLD, dict(HOLD, key='space', duration_ms=100)], start=2))
    h.advance(s, 205)
    assert s.next_deadline == .5
    h.advance(s, 500)
    h.advance(s, 600)
    assert s.stats()['completed_steps'] == 2
    assert h.journal[-1][2] == ('w', 'space')
    h.advance(s, 700)
    h.advance(s, 1200)
    assert s.finished and not s.held
    assert h.events == [('w', True), ('space', True), ('space', False), ('space', True),
                        ('space', False), ('w', False)]
    assert s.stats()['completed_steps'] == s.stats()['total_steps'] == 4
    assert s.stats()['carried'] == ['w'] and s.stats()['headroom_ms'] == 400
    assert h.journal[-1][0].step == 2 and h.journal[-1][2] == ()


def test_navigation_deadline_for_carried_key_and_direction_change():
    h = Harness()
    s = h.navigation()
    h.advance(s, 0)
    s.offer(proposal())
    h.advance(s, 275)
    assert s.next_deadline == .6
    h.advance(s, 600)
    assert s.completed == {0} and s.next_deadline == 1.2
    assert h.events == [('w', True)]
    h.advance(s, 1200)
    assert s.stats()['completed_steps'] == 2
    h = Harness()
    s = h.navigation()
    h.advance(s, 0)
    s.offer(proposal([dict(HOLD, key='a')]))
    h.advance(s, 600)
    assert h.events == [('w', True), ('w', False), ('a', True)]
    s.release()
    assert h.journal[-1][2] == ()


@pytest.mark.parametrize('case', ['late', 'stop', 'finish', 'cancel', 'miss', 'revision', 'expired', 'gap', 'conflict'])
def test_no_stale_or_unauthorized_suffix(case):
    h = Harness()
    s = h.navigation()
    h.advance(s, 0)
    if case == 'late':
        h.now = .6
    p = proposal([dict(HOLD, key='a')])
    s.offer(Proposal(case, (), 7, 'halt', 12) if case in ('stop', 'finish') else p)
    if case == 'cancel':
        h.cancelled = True
    if case == 'conflict':
        h.reject = 'a'
    h.advance(s, 600, valid=case != 'miss', revision=int(case == 'revision'),
              since=.5 if case == 'gap' else 0., sample_age=.081 if case == 'expired' else 0.)
    assert not s.held and h.events == [('w', True), ('w', False)]
    if case == 'late':
        assert s.outcome == 'late'
    if case == 'stop':
        assert s.stop_reason == 'visual_stop'
    if case == 'conflict':
        assert s.conflicts == 1
    with pytest.raises(ComputerUseError):
        s.offer(p)


@pytest.mark.parametrize('steps,offset', [
    ([dict(HOLD, key='f')], 600), ([dict(HOLD, key='d')], 600), ([dict(HOLD, key='space')], 600),
    ([dict(HOLD, duration_ms=701)], 600), ([dict(HOLD, at_ms=1)], 600),
    ([dict(action='click', x=0, y=0)], 0), ([dict(HOLD, duration_ms=1260)], 0),
    ([HOLD, dict(HOLD, key='space', at_ms=600, duration_ms=50)], 0),
    ([HOLD, dict(action='move_relative', dx=500, dy=0, duration_ms=900)], 0),
])
def test_envelope_rejects_escalation_and_unjoinable_segments(steps, offset):
    with pytest.raises(ComputerUseError):
        NAV.segment(steps, offset=offset)


def test_strict_proposals_and_control_sets():
    for fields in (dict(kind='append'), dict(kind='stop', steps=[HOLD]), dict(kind='done')):
        with pytest.raises(ValueError):
            MotionDecision(summary='x', **fields)
    for controls in (['space'], ['w', 'w'], ['w', 'f']):
        with pytest.raises(ValueError):
            Continuation(controls=controls, anchor=BOX, max_ms=1200)
    with pytest.raises(ComputerUseError):
        NAV.segment([])


def test_navigation_joins_two_long_segments_without_losing_step_indices():
    h = Harness()
    steps = [HOLD] + [dict(HOLD, key='space', duration_ms=50, at_ms=i*60) for i in range(10)]
    scheduler = h.navigation(steps)
    h.advance(scheduler, 0)
    decision = MotionDecision(kind='append', summary='continue', steps=steps)
    scheduler.offer(proposal(decision.steps, start=len(steps)))
    for ms in range(10, 1210, 10):
        h.advance(scheduler, ms)
    assert scheduler.finished and not scheduler.held
    assert scheduler.stats()['completed_steps'] == scheduler.stats()['total_steps'] == 22
    assert h.events.count(('w', True)) == h.events.count(('w', False)) == 1
    assert h.events.count(('space', True)) == 20


@pytest.mark.parametrize('overlap,gap', [(0, 0), (40, -40), (300, -120)])
def test_from_approach_to_input_in_one_tick(overlap, gap):
    h = Harness()
    s = h.approach(overlap)
    h.advance(s, 0, valid=False)
    h.advance(s, 100)
    if overlap:
        assert h.events == [('w', True), ('f', True)]
        assert h.journal[-1][2] == ('w', 'f')
    else:
        assert h.events == [('w', True), ('w', False), ('f', True)]
    h.advance(s, 141 if gap == -40 else 220)
    h.advance(s, 220)
    assert s.finished and h.journal[-1][2] == ()
    assert abs(s.stats()['handoff_gap_ms'] - gap) <= 1


def test_cue_near_limit_and_conflict_do_not_extend_approach():
    h = Harness()
    s = h.approach(100)
    h.advance(s, 0, valid=False)
    h.advance(s, 495)
    assert s.next_deadline == .5
    h.advance(s, 500)
    assert h.events[-1] == ('w', False)
    h.cancelled = True
    h.advance(s, 501)
    assert not s.held and h.events[-1] == ('f', False)
    h = Harness()
    h.reject = 'f'
    s = h.approach()
    h.advance(s, 0, valid=False)
    h.advance(s, 20)
    assert h.events == [('w', True), ('w', False)] and not s.held
    assert s.stop_reason == 'approach_ended'


def test_failure_on_one_release_attempts_both_and_reports_unreleased_key():
    h = Harness()
    s = h.approach()
    h.advance(s, 0, valid=False)
    h.advance(s, 30)
    h.fail = 'f'
    with pytest.raises(ComputerUseError, match='release failed'):
        s.release()
    assert s.held and h.events[-2:] == [('f', False), ('w', False)]
    h.fail = None
    s.release()
    assert not s.held


def test_disallow_impossible_overlap():
    with pytest.raises(ValueError):
        Policy(**CUE, approach=dict(key='a', max_ms=100, overlap_ms=200))


@pytest.mark.parametrize('side_ms,release_ms,reason', [(210, 210, 'diagonal_ended'), (450, 320, 'cue')])
def test_diagonal_approach_straightens_without_restarting_movement(side_ms, release_ms, reason):
    h = Harness()
    s = h.approach(80, dict(key='a', duration_ms=side_ms))
    h.advance(s, 0, valid=False)
    assert h.journal[-1][2] == ('w', 'a')
    assert s.next_deadline == pytest.approx(side_ms / 1000)
    h.advance(s, 210, valid=False)
    h.advance(s, 320)
    assert h.journal[-1][2] == ('w', 'f')
    h.advance(s, 400)
    h.advance(s, 440)
    assert h.events == [('w',True),('a',True),('a',False),('f',True),('w',False),('f',False)]
    stats = s.stats()
    side = stats['movement_inputs'][2]
    assert (side['at_ms'], side['reason']) == (release_ms, reason)
    assert stats['handoff_gap_ms'] == -80
    assert not s.held and s.finished


@pytest.mark.parametrize('loss', ['cancel', 'age', 'anchor', 'revision', 'limit'])
def test_diagonal_stops_both_directions_on_loss(loss):
    h = Harness()
    s = h.approach(diagonal=dict(key='d', duration_ms=500))
    h.advance(s, 1, valid=False)
    h.cancelled = loss == 'cancel'
    h.advance(s, 505 if loss == 'limit' else 40, sample_age=.2 if loss == 'age' else 0,
              scene_streak=int(loss != 'anchor'), revision=int(loss == 'revision'))
    assert h.events == [('w',True),('d',True),('d',False),('w',False)]
    assert s.approach_aborted and not s.held


def test_diagonal_preflight_and_interleaved_physical_press():
    h = Harness()
    s = h.approach(diagonal=dict(key='a', duration_ms=300))
    h.reject = 'a'
    h.advance(s, 0, valid=False)
    assert not h.events
    h.verify_reflex = lambda key, *_: key != 'a' or not h.events
    h.advance(s, 30, valid=False)
    assert h.events == [('w',True),('w',False)] and not s.held
    assert s.approach_aborted and s.conflicts == 2


def test_diagonal_release_failure_still_releases_primary_and_retries_only_failed_key():
    h = Harness()
    s = h.approach(diagonal=dict(key='a', duration_ms=300))
    h.advance(s, 0, valid=False)
    h.fail = 'a'
    with pytest.raises(ComputerUseError, match='release failed'):
        s.release()
    assert h.events[-2:] == [('a',False),('w',False)] and s.held
    h.fail = None
    s.release()
    assert not s.held and h.events[-1] == ('a',False)


@pytest.mark.parametrize('other,ms,control,hold', [
    ('w', 100, 'f', 'none'), ('s', 100, 'f', 'none'), ('a', 501, 'f', 'none'),
    ('a', 49, 'f', 'none'), ('a', 120, 'a', 'none'), ('a', 200, 'f', 'a')])
def test_diagonal_requires_perpendicular_distinct_authorized_controls(other, ms, control, hold):
    with pytest.raises(ValueError):
        Policy(**dict(CUE, control=control, tuning=dict(player_hold=hold)),
               approach=dict(key='w', max_ms=500, diagonal=dict(key=other, duration_ms=ms)))


def _step_clock(*readings):
    seq = iter(readings)
    last = readings[-1]
    return lambda: next(seq, last)


def _fresh_signal(at, *, valid=True):
    return Signal(2, at, at, 0, Match(1., 11, 11, 1, 1), dict(player_available=True), 0. if valid else None, int(valid), 1)


@pytest.mark.parametrize('entry_s,edge_s,done,outcome', [
    (.349999, .349999, False, 'pending'),
    (.349999, .350000, True, 'late'),
    (.349999, .350001, True, 'late'),
    (.350001, .350001, True, 'late'),
])
def test_navigation_boundary_crossing_marks_unanswered_review_late(entry_s, edge_s, done, outcome):
    h = Harness()
    s = h.navigation([dict(HOLD, duration_ms=350)])
    h.advance(s, 0)
    s.clock = _step_clock(entry_s, edge_s)
    s.tick(_fresh_signal(.349), 0, TUNING, lambda: False)
    assert s.finished is done and s.held is (not done)
    assert s.outcome == outcome and s.stats()['continuation'] == outcome
    assert h.events == ([('w', True), ('w', False)] if done else [('w', True)])
    s.clock = lambda: .351
    s.tick(_fresh_signal(.349), 0, TUNING, lambda: False)
    assert s.finished and not s.held and h.events == [('w', True), ('w', False)]
    assert s.outcome == 'late' and s.stats()['continuation'] == 'late'
    assert s.stats()['completed_steps'] == s.stats()['total_steps'] == 1


@pytest.mark.parametrize('mode', ['carry', 'turn', 'finish'])
def test_navigation_boundary_crossing_preserves_timely_proposal(mode):
    h = Harness()
    short = dict(HOLD, duration_ms=350)
    s = h.navigation([short])
    h.advance(s, 0)
    h.now = .2
    if mode == 'finish':
        p = Proposal('finish', (), 7, 'done', 10)
    else:
        next_step = short if mode == 'carry' else dict(short, key='a')
        p = Proposal('append', tuple(NAV.segment([next_step], offset=350, first_step=1)), 7, mode, 10)
    s.offer(p)
    s.clock = _step_clock(.349999, .350001)
    s.tick(_fresh_signal(.349), 0, TUNING, lambda: False)
    if mode == 'carry':
        assert not s.finished and s.held and h.events == [('w', True)]
        assert s.outcome == 'append' and s.completed == {0} and s.down == {'w': 1}
        assert s.next_deadline == pytest.approx(.7)
        s.clock = h.clock
        h.advance(s, 700)
        assert s.finished and not s.held and h.events == [('w', True), ('w', False)]
        assert s.outcome == 'append' and s.stats()['completed_steps'] == 2
    elif mode == 'turn':
        assert not s.finished and s.held and h.events == [('w', True), ('w', False), ('a', True)]
        assert s.outcome == 'append' and s.stats()['continuation'] == 'append'
    else:
        assert s.finished and not s.held and h.events == [('w', True), ('w', False)]
        assert s.outcome == 'finish' and s.stats()['continuation'] == 'finish'


def test_navigation_boundary_crossing_preserves_disabled_cancelled_and_scene_lost():
    h = Harness()
    s = h.navigation([dict(HOLD, duration_ms=350)], review=False)
    h.advance(s, 0)
    s.clock = _step_clock(.349999, .350001)
    s.tick(_fresh_signal(.349), 0, TUNING, lambda: False)
    assert s.finished and not s.held and h.events == [('w', True), ('w', False)]
    assert s.outcome == 'disabled' and s.stats()['continuation'] == 'disabled'

    for stop, cancelled, valid in (('cancelled', True, True), ('scene_lost', False, False)):
        h = Harness()
        s = h.navigation([dict(HOLD, duration_ms=350)])
        h.advance(s, 0)
        s.clock = _step_clock(.349999, .350001)
        s.tick(_fresh_signal(.349, valid=valid), 0, TUNING, lambda: cancelled)
        assert s.stop_reason == stop and not s.held and h.events == [('w', True), ('w', False)]
        assert s.outcome == 'pending' and s.stats()['continuation'] == 'pending'
