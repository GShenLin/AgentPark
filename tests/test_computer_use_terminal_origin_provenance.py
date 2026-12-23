"""Independent tests for origin-frame provenance of promoted rechecks, retry chains, and eventless reflexes."""
from __future__ import annotations

import pytest

from src.computer_use.realtime.action_space import CombatReflex
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.policy import Signal, Tuning
from tests.test_computer_use_cue_rechecks import BAR
from tests.test_computer_use_live_cadence import REGION, RULES, scheduler_fixture
from tests.test_computer_use_terminal_screen_invalidation import _sig


@pytest.mark.parametrize(('mode', 'cut'), [
    ('old', 1240), ('renewed', 1240), ('direct', 1240), ('control', 1240),
    ('old', 1169), ('old', 1170), ('old', 1171),
])
def test_promoted_delayed_cue_action_retires_by_origin_crossing_frame(mode: str, cut: int):
    """A delayed cue reflex promoted from rechecks.pending retires by its originating crossing frame, not event.frame."""
    w, edges, tick = scheduler_fixture()
    p = Drive(view='pan', keys=[], cues=[
        dict(RULES[0], hold_ms=500, priority=2, priority_ms=240),
        dict(BAR, delay_ms=80),
    ])
    w.pending = (1, p)
    w.pending_source = (900, False)
    tick(1.0)
    tick(1.10, 0)
    tick(1.17, 1, levels=((1, 0.4),))
    tick(1.22, levels=((1, 0.4),))
    assert w.reactions.rechecks.pending[1].frame == 1170

    w.pending = (2, Drive(view='pan', keys=['w'], cues=p.cues, review_ms=1400))
    w.pending_source = (1260, False)
    tick(1.31, 1 if mode == 'renewed' else None, generation=2, levels=((1, 0.24),))
    tick(1.37, 1 if mode == 'direct' else None, generation=2, levels=((1, 0.23),))
    ev = w.chunks.cue_events[-1]
    assert ev['triggered'] and ev['frame'] == 1370 and not ev['presses'] and not w.reactions.rechecks.pending

    if mode != 'control':
        w.retire_stale_actions_for_terminal_view(_sig(cut, cut / 1000, 1))
    start = len(edges)
    for t in (1.38, 1.42, 1.455, 1.50, 1.56, 1.58):
        tick(t, generation=2, levels=((1, 0.23),))

    expect_d = mode != 'old' or cut <= 1170
    assert (('d', True) in edges) is expect_d
    assert ev['frame'] == 1370
    assert ev.get('rechecked_from') == (None if mode == 'direct' else 1310 if mode == 'renewed' else 1170)
    assert ev['state'] == ('finished' if expect_d else 'cancelled')
    assert w.generation == 2 and 'w' in w.down and w.awaiting_feedback_frame(1.58)
    if not expect_d:
        assert edges[start:] == [('w', True)]
        assert ev['presses'] == {}
        assert w.visual.history[-1]['policy'] == 1 and w.visual.urgent is False


@pytest.mark.parametrize('confirm', [False, True])
def test_recheck_promoted_retry_cannot_launder_stale_crossing_origin(confirm: bool):
    """A retry scheduled after a recheck-promoted attempt retains the root crossing origin against delayed confirm."""
    w, edges, tick = scheduler_fixture()
    cue = dict(BAR, hold_ms=80, cooldown_ms=360, recheck_below_ms=350, retry_below=1, confirmations=2)
    p = Drive(view='pan', keys=[], cues=[dict(RULES[0], hold_ms=500, priority=2, priority_ms=240), cue])
    w.pending = (1, p)
    w.pending_source = (900, False)
    tick(1.0)
    tick(1.10, 0)
    tick(1.17, 1, levels=((1, 0.40),), bars=((1, 0.40),))
    tick(1.22, levels=((1, 0.35),), bars=((1, 0.35),))
    assert w.reactions.rechecks.pending[1].source_frame == 1170

    w.pending = (2, Drive(view='pan', keys=['w'], cues=p.cues, review_ms=2000))
    w.pending_source = (1260, False)
    tick(1.31, generation=2, levels=((1, 0.30),), bars=((1, 0.30),))
    # Attempt 1 promotes at F1370 from blocked F1170 -> schedules retry pending with frame=1370, origin_frame=1170.
    tick(1.37, generation=2, levels=((1, 0.28),), bars=((1, 0.28),))
    pending = w.reactions.rechecks.pending[1]
    assert pending.frame == 1370 and pending.source_frame == 1170
    # Let attempt 1 finish and gather 2 post-action bar confirmations before F1240 confirm arrives.
    for t in (1.46, 1.50, 1.55):
        tick(t, generation=2, levels=((1, 0.25),), bars=((1, 0.25),))
    assert edges.count(('d', True)) == 1

    if confirm:
        w.retire_stale_actions_for_terminal_view(_sig(1240, 1.24, 1))
        assert 1 not in w.reactions.rechecks.pending
    for t in (1.74, 1.78, 1.84, 1.90):
        tick(t, generation=2, levels=((1, 0.22),), bars=((1, 0.22),))

    assert edges.count(('d', True)) == (1 if confirm else 2)
    assert w.generation == 2 and 'w' in w.down and w.awaiting_feedback_frame(1.90)


@pytest.mark.parametrize('fresh', [False, True])
def test_multihop_retry_chain_preserves_root_origin_across_promoted_attempt(fresh: bool):
    """Attempt 2 promoted with delay_ms from an earlier attempt retains root origin F1100 vs fresh F1310."""
    w, edges, tick = scheduler_fixture()
    cue = dict(BAR, delay_ms=80, hold_ms=80, cooldown_ms=360, recheck_below_ms=350, retry_below=2, confirmations=2)
    p = Drive(view='pan', keys=[], cues=[cue])
    w.pending = (1, p)
    w.pending_source = (900, False)
    tick(1.0)
    if not fresh:
        tick(1.10, 0, levels=((0, 0.30),), bars=((0, 0.30),))
        for t in (1.20, 1.27, 1.31):
            tick(t, levels=((0, 0.26),), bars=((0, 0.26),))
        assert edges.count(('d', True)) == 1
    w.pending = (2, Drive(view='pan', keys=['w'], cues=p.cues, review_ms=2000))
    w.pending_source = (1260, False)
    if fresh:
        tick(1.31, 0, generation=2, levels=((0, 0.30),), bars=((0, 0.30),))
        for t in (1.41, 1.48, 1.52):
            tick(t, generation=2, levels=((0, 0.26),), bars=((0, 0.26),))
        assert edges.count(('d', True)) == 1
        promote_t = 1.68
    else:
        tick(1.35, generation=2, levels=((0, 0.25),), bars=((0, 0.25),))
        promote_t = 1.47

    tick(promote_t, generation=2, levels=((0, 0.24),), bars=((0, 0.24),))
    active = w.chunks.reflex
    assert active is not None and active.event is not None and not active.event['presses']
    assert active.source_frame == (1310 if fresh else 1100)
    assert w.reactions.rechecks.pending[0].source_frame == (1310 if fresh else 1100)

    w.retire_stale_actions_for_terminal_view(_sig(1240, 1.24, 1))
    for dt in (0.04, 0.085, 0.13, 0.19):
        tick(promote_t + dt, generation=2, levels=((0, 0.22),), bars=((0, 0.22),))

    assert edges.count(('d', True)) == (2 if fresh else 1)
    assert active.event['state'] == ('finished' if fresh else 'cancelled')
    assert (0 in w.reactions.rechecks.pending) is fresh


@pytest.mark.parametrize('simulate_extra_helper', [False, True])
@pytest.mark.parametrize('fresh', [False, True])
def test_eventless_hit_reflex_retires_only_stale_origin_without_fabricating_event(
    fresh: bool, simulate_extra_helper: bool,
):
    """Eventless hit_reflex keeps event=None and retires stale F1170 while preserving fresh F1310."""
    w, edges, tick = scheduler_fixture()
    w.reactions.config = CombatReflex(
        on_hit='chunk', hit_chunk=dict(steps=[dict(control='d', at_ms=160, duration_ms=75)]),
    )
    w.pending = (1, Drive(view='pan', keys=[]))
    w.pending_source = (900, False)
    tick(1.0)
    tick(1.17, status_revision=0 if fresh else 1)
    w.pending = (2, Drive(view='pan', keys=['w'], review_ms=1400))
    w.pending_source = (1260, False)
    tick(1.31, generation=2, status_revision=1)
    active = w.chunks.reflex
    assert active is not None and active.reason == 'hit_reflex' and active.event is None
    assert active.source_frame == (1310 if fresh else 1170)

    w.retire_stale_actions_for_terminal_view(_sig(1240, 1.24, 1))
    if simulate_extra_helper:
        w.chunks.retire_stale_reflexes(1240)
    for t in (1.334, 1.37, 1.42, 1.472, 1.52, 1.58):
        tick(t, generation=2, status_revision=1)

    assert (('d', True) in edges) is fresh
    assert active.event is None
    assert w.generation == 2 and 'w' in w.down
    assert w.visual.history[-1]['kind'] == 'prior_terminal_view' and w.visual.history[-1]['urgent'] is False


@pytest.mark.parametrize('kind', ['threat_reflex', 'watch_reflex'])
@pytest.mark.parametrize('fresh', [False, True])
def test_eventless_threat_and_watch_reflexes_retire_by_source_frame(kind: str, fresh: bool):
    """Eventless threat_reflex and watch_reflex pass exact signal.seq source_frame with event=None."""
    w, edges, _ = scheduler_fixture()
    if kind == 'threat_reflex':
        w.reactions.config = CombatReflex(
            on_threat_flash=dict(steps=[dict(control='d', at_ms=160, duration_ms=75)]),
        )
        drive1 = Drive(view='pan', keys=[])
        drive2 = Drive(view='pan', keys=['w'], review_ms=1400)
    else:
        watch = dict(region=REGION, control='d', hold_ms=260, threshold=0.1)
        drive1 = Drive(view='pan', keys=[], watch=watch)
        drive2 = Drive(view='pan', keys=['w'], watch=watch, review_ms=1400)

    def step(t: float, *, gen: int, trigger: bool = False):
        w.clock = lambda: t
        sig = Signal(
            revision=1, seq=round(t * 1000), captured=t, arrived=t, since=1.0, streak=2,
            match=DriveMatch(
                score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen, offset=None,
                threat_flash=(kind == 'threat_reflex' and trigger),
                watch_triggered=(kind == 'watch_reflex' and trigger),
            ),
            controls=(),
        )
        w.tick(sig, 1, Tuning(), lambda: False)

    w.pending = (1, drive1)
    w.pending_source = (900, False)
    step(1.0, gen=1)
    step(1.17, gen=1, trigger=not fresh)
    w.pending = (2, drive2)
    w.pending_source = (1260, False)
    step(1.31, gen=2, trigger=fresh)
    active = w.chunks.reflex
    assert active is not None and active.reason == kind and active.event is None
    assert active.source_frame == (1310 if fresh else 1170)

    w.retire_stale_actions_for_terminal_view(_sig(1240, 1.24, 1))
    assert (w.chunks.reflex is active) is fresh
    for t in (1.34, 1.40, 1.48, 1.54):
        step(t, gen=2)
    if kind == 'threat_reflex':
        assert (('d', True) in edges) is fresh
    else:
        assert ('d', False) in edges or fresh
        if not fresh:
            assert 'd' not in w.down and 'w' in w.down
    assert active.event is None
    assert w.generation == 2 and w.awaiting_feedback_frame(1.58)
