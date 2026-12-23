"""Portable offline regressions for delayed observation_lost across cue rechecks, delayed promotions, and retry chains.

Complements test_computer_use_delayed_observation_loss.py and test_computer_use_terminal_origin_provenance.py
without relying on .runtime artifacts or real input devices.
"""
from __future__ import annotations

import pytest

from src.computer_use.realtime.action_space import ActionChunk, ChunkAction, CombatReflex
from src.computer_use.realtime.chunk_state import ActiveChunkState
from src.computer_use.realtime.color_cues import CueEdge
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.visual_events import ConfirmedStateChange
from tests.test_computer_use_live_cadence import scheduler_fixture

BAR_REGION = Box(x=0, y=0, width=24, height=24)


def _bar_cue(*, delay_ms: int = 0, retry_below: int = 0) -> dict:
    return dict(
        region=BAR_REGION,
        hue=120,
        control='d',
        pattern='left_bar',
        below=0.5,
        confirmations=1,
        hold_ms=90,
        delay_ms=delay_ms,
        cooldown_ms=675,
        recheck_below_ms=780,
        retry_below=retry_below,
    )


def _loss_sig(seq: int = 217, t: float = 10.85, gen: int = 1) -> Signal:
    return Signal(
        revision=1,
        seq=seq,
        captured=t,
        arrived=t,
        since=1.0,
        streak=2,
        match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen, offset=None),
        controls=(),
    )


def _seq_fixture():
    writer, edges, _ = scheduler_fixture()
    now_box = [1.0]
    writer.clock = lambda: now_box[0]

    def step(seq: int, *, gen: int, cue: int | None = None, level: float | None = 0.25, status_revision: int = 0):
        t = seq * 0.05
        now_box[0] = t
        levels = () if level is None else ((0, level),)
        match = DriveMatch(
            score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen, offset=None,
            status_revision=status_revision, response_levels=levels, cue_levels=levels,
            cue_edges=() if cue is None else (CueEdge(cue),),
        )
        sig = Signal(revision=1, seq=seq, captured=t, arrived=t, since=1.0, streak=2, match=match, controls=())
        writer.tick(sig, 1, Tuning(), lambda: False)

    return writer, edges, step


@pytest.mark.parametrize(
    'scenario,loss,expect_second_d',
    [
        ('cross_216', True, False),
        ('retry_210', True, False),
        ('cross_217_same_frame', True, True),
        ('cross_218_fresh', True, True),
        ('newcross_222', True, True),
        ('cross_216', False, True),
        ('retry_210', False, True),
    ],
)
def test_delayed_observation_loss_under_active_gen2_retires_stale_pending_rechecks_and_preserves_fresh(
    scenario: str, loss: bool, expect_second_d: bool,
):
    """Under active fresh Gen 2, delayed Gen 1 observation_lost retires pre-217 pending rechecks/retries only."""
    writer, edges, step = _seq_fixture()
    is_retry = scenario.startswith('retry')
    cues = [_bar_cue(delay_ms=0, retry_below=1 if is_retry else 0)]
    writer.pending = (1, Drive(view='pan', keys=[], cues=cues, review_ms=1000))
    writer.pending_source = (100, True)
    step(200, gen=1, level=0.7)

    # Gen 1 initial bar crossing at f210 presses and releases d by f212.
    step(210, gen=1, cue=0, level=0.25)
    step(212, gen=1, level=0.25)
    assert ('d', True) in edges and ('d', False) in edges

    # Optional cooldown-blocked re-crossing at f216 / f217 / f218 before Gen 2 activates.
    if scenario == 'cross_216':
        step(216, gen=1, cue=0, level=0.25)
        assert writer.reactions.rechecks.pending[0].frame == 216
    elif scenario == 'cross_217_same_frame':
        step(217, gen=1, cue=0, level=0.25)
        assert writer.reactions.rechecks.pending[0].frame == 217
    elif scenario == 'cross_218_fresh':
        step(218, gen=1, cue=0, level=0.25)
        assert writer.reactions.rechecks.pending[0].frame == 218
    elif scenario == 'newcross_222':
        step(216, gen=1, cue=0, level=0.25)
        assert writer.reactions.rechecks.pending[0].frame == 216

    # Fresh Gen 2 (src=218) inherits cues + independent travel key 'w' and activates on f219.
    writer.pending = (2, Drive(view='pan', keys=['w'], travel=True, cues=cues, review_ms=2100))
    writer.pending_source = (218, True)
    step(219, gen=2, level=0.25)
    assert writer.generation == 2 and ('w', True) in edges

    if scenario == 'newcross_222':
        step(220, gen=2, level=0.7)
        step(222, gen=2, cue=0, level=0.25)
        assert writer.reactions.rechecks.pending[0].frame == 222

    # Active stillness reflex must not be touched by observation_lost (no terminal/stillness mixing).
    writer.chunks.trigger_reflex(
        ActionChunk(steps=[ChunkAction(control='a', duration_ms=100)]),
        'stillness',
        222 * 0.05,
        cooldown_ms=0,
        source_frame=215,
        generation=1,
    )

    if loss:
        retired = writer.retire_combat_policy(_loss_sig(seq=217, t=217 * 0.05, gen=1))
        assert retired == ()
        ev = writer.visual.history[-1]
        assert ev['kind'] == 'observation_lost' and ev['policy'] == 1
        assert ev['urgent'] is False and ev['refresh_review'] is False
        assert writer.visual.last_terminal_view == -1 and writer.visual.last_gauge_loss == -1
        assert writer.chunks.reflex is not None and writer.chunks.reflex.reason == 'stillness'

    edges_before_recheck = len(edges)
    for seq in range(223, 228):
        step(seq, gen=2, level=0.25)

    new_d_presses = [e for e in edges[edges_before_recheck:] if e == ('d', True)]
    assert bool(new_d_presses) is expect_second_d
    assert writer.generation == 2 and writer.awaiting_feedback_frame(227 * 0.05)


@pytest.mark.parametrize(
    'scenario,loss,expect_delayed_d',
    [
        ('cross_216', True, False),
        ('retry_210', True, False),
        ('newcross_222', True, True),
        ('cross_216', False, True),
    ],
)
def test_delayed_observation_loss_cancels_unstarted_promoted_cue_and_attributes_loss_to_gen1(
    scenario: str, loss: bool, expect_delayed_d: bool,
):
    """When old f216/f210 is already promoted to a 135ms delayed reflex on f224 (policy=2), f217 loss cancels it and stays policy=1."""
    writer, edges, step = _seq_fixture()
    is_retry = scenario == 'retry_210'
    cues = [_bar_cue(delay_ms=135, retry_below=1 if is_retry else 0)]
    writer.pending = (1, Drive(view='pan', keys=[], cues=cues, review_ms=1000))
    writer.pending_source = (100, True)
    step(200, gen=1, level=0.7)

    # First press triggers at f210 and dispatches at f213 (135ms delay), releasing by f215.
    step(210, gen=1, cue=0, level=0.25)
    for seq in range(211, 216):
        step(seq, gen=1, level=0.25)
    assert ('d', True) in edges and ('d', False) in edges

    if scenario in ('cross_216', 'newcross_222'):
        step(216, gen=1, cue=0, level=0.25)

    writer.pending = (2, Drive(view='pan', keys=['w'], travel=True, cues=cues, review_ms=2100))
    writer.pending_source = (218, True)
    step(219, gen=2, level=0.25)
    if scenario == 'newcross_222':
        step(220, gen=2, level=0.7)
        step(222, gen=2, cue=0, level=0.25)

    # Promote recheck on f224 (pending becomes empty; first press scheduled 135ms later at f227).
    for seq in (223, 224):
        step(seq, gen=2, level=0.25)
    promoted = writer.chunks.cue_events[-1]
    assert promoted['triggered'] is True and promoted['frame'] == 224 and promoted['policy'] == 2
    assert promoted['presses'] == {} and not writer.reactions.rechecks.pending
    expected_recheck = 210 if is_retry else (222 if scenario == 'newcross_222' else 216)
    assert promoted['rechecked_from'] == expected_recheck

    edges_before = len(edges)
    if loss:
        retired = writer.retire_combat_policy(_loss_sig(seq=217, t=217 * 0.05, gen=1))
        assert retired == ()
        loss_ev = writer.visual.history[-1]
        # Crucial attribution check: Gen 1 observation_lost must NEVER be misattributed to Gen 2!
        assert loss_ev['kind'] == 'observation_lost' and loss_ev['policy'] == 1
        assert loss_ev['urgent'] is False and loss_ev['refresh_review'] is False

    for seq in range(225, 230):
        step(seq, gen=2, level=0.25)

    new_d_presses = [e for e in edges[edges_before:] if e == ('d', True)]
    assert bool(new_d_presses) is expect_delayed_d
    assert promoted['frame'] == 224 and promoted['policy'] == 2 and promoted['rechecked_from'] == expected_recheck
    assert promoted['state'] == ('finished' if expect_delayed_d else 'cancelled')
    assert writer.chunks.cue_events[0]['presses'].get('d', 0) == 1


@pytest.mark.parametrize(
    'scenario,loss,retries,expect_third_d',
    [
        ('retry_210', True, 2, False),
        ('cross_216', True, 2, False),
        ('retry_210', False, 2, True),
        ('cross_216', False, 2, True),
        ('cross_217_same_frame', True, 2, True),
        ('newcross_222', True, 2, True),
        ('retry_210', True, 0, False),
    ],
)
def test_multi_retry_chain_preserves_origin_frame_and_stops_old_chain_after_late_loss(
    scenario: str, loss: bool, retries: int, expect_third_d: bool,
):
    """After f224 executes attempt 2 and queues attempt 3 (crossing.frame=224), late f228 loss still checks origin_frame."""
    writer, edges, step = _seq_fixture()
    cues = [_bar_cue(delay_ms=0, retry_below=retries)]
    writer.pending = (1, Drive(view='pan', keys=[], cues=cues, review_ms=1000))
    writer.pending_source = (100, True)
    step(200, gen=1, level=0.7)

    step(210, gen=1, cue=0, level=0.25)
    step(212, gen=1, level=0.25)
    if scenario == 'cross_216':
        step(216, gen=1, cue=0, level=0.25)
    elif scenario == 'cross_217_same_frame':
        step(217, gen=1, cue=0, level=0.25)
    elif scenario == 'newcross_222':
        step(216, gen=1, cue=0, level=0.25)

    writer.pending = (2, Drive(view='pan', keys=['w'], travel=True, cues=cues, review_ms=3000))
    writer.pending_source = (218, True)
    step(219, gen=2, level=0.25)
    if scenario == 'newcross_222':
        step(220, gen=2, level=0.7)
        step(222, gen=2, cue=0, level=0.25)

    # Advance through f224..f227 so attempt 2 fires and releases, queuing attempt 3 with frame=224.
    for seq in range(223, 228):
        step(seq, gen=2, level=0.25)

    if retries == 0:
        assert [e for e in edges if e == ('d', True)] == [('d', True)]
        assert not writer.reactions.rechecks.pending
        return

    assert len([e for e in edges if e == ('d', True)]) == 2
    pending = writer.reactions.rechecks.pending[0]
    assert pending.frame == 224  # Actual prior recheck time is preserved, never overwritten with origin.
    expected_origin = 210 if scenario == 'retry_210' else (
        217 if scenario == 'cross_217_same_frame' else (222 if scenario == 'newcross_222' else 216)
    )
    assert pending.source_frame == expected_origin

    edges_before_third = len(edges)
    if loss:
        writer.retire_combat_policy(_loss_sig(seq=217, t=217 * 0.05, gen=1))
        assert writer.visual.history[-1]['policy'] == 1

    for seq in range(228, 243):
        step(seq, gen=2, level=0.25)

    third_presses = [e for e in edges[edges_before_third:] if e == ('d', True)]
    assert bool(third_presses) is expect_third_d
    if expect_third_d:
        last_ev = writer.chunks.cue_events[-1]
        assert last_ev['triggered'] is True and last_ev['rechecked_from'] == 224


def test_active_chunk_state_unified_source_frame_contract_covers_base_and_eventless_reflexes():
    """ActiveChunkState exposes a single int source_frame=-1 contract shared by base chunks and eventless reflexes."""
    assert ActiveChunkState.__dataclass_fields__['source_frame'].default == -1
    writer, edges, tick = scheduler_fixture()
    writer.reactions.config = CombatReflex(
        on_hit='chunk',
        hit_chunk=dict(steps=[dict(control='d', at_ms=160, duration_ms=75)]),
    )

    # Base chunk state-change retirement uses source_frame cleanly.
    chunk = ActionChunk(steps=[ChunkAction(control='a', at_ms=200, duration_ms=50)])
    writer.chunks.set_policy(chunk, [], 1.0, generation=2, source_frame=218, requires_unchanged=True)
    assert writer.chunks.base is not None and writer.chunks.base.source_frame == 218
    assert writer.chunks.retire_unstarted_if_stale(ConfirmedStateChange(kind='damage', frame=218, policy=2)) is False
    assert writer.chunks.retire_unstarted_if_stale(ConfirmedStateChange(kind='damage', frame=219, policy=2)) is True

    # Eventless hit_reflex uses the same source_frame field: f216 retires on f217 loss, f217 survives.
    for src_frame, expect_fired in ((216, False), (217, True)):
        w2, e2, s2 = _seq_fixture()
        w2.reactions.config = CombatReflex(
            on_hit='chunk',
            hit_chunk=dict(steps=[dict(control='d', at_ms=160, duration_ms=75)]),
        )
        w2.pending = (1, Drive(view='pan', keys=[]))
        w2.pending_source = (100, False)
        s2(200, gen=1, level=None)
        s2(src_frame, gen=1, level=None, status_revision=1)
        assert w2.chunks.reflex is not None and w2.chunks.reflex.source_frame == src_frame
        w2.pending = (2, Drive(view='pan', keys=['w'], travel=True, review_ms=1400))
        w2.pending_source = (218, False)
        s2(219, gen=2, level=None, status_revision=1)
        w2.retire_combat_policy(_loss_sig(seq=217, t=217 * 0.05, gen=1))
        for seq in range(220, 226):
            s2(seq, gen=2, level=None, status_revision=1)
        assert (('d', True) in e2) is expect_fired
