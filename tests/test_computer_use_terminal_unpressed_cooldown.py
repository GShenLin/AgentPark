"""Portable offline regressions for unpressed terminal-retired cooldown release and eventless press attribution.

Verifies that:
- A reflex cancelled by terminal-view invalidation before dispatching any real press restores its prior
  cooldown slot instead of blocking fresh post-confirmation triggers.
- Any reflex that actually dispatched a primary or shared press (including eventless hit/threat/watch
  reflexes) sets has_dispatched_press=True without fabricating event logs and preserves real cooldowns.
- Coalescing before confirmation, no-confirmation controls, prior real cooldown restoration, and
  observation_lost semantics remain intact.
"""
from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from src.computer_use.realtime.action_space import CombatReflex
from src.computer_use.realtime.color_cues import ColorOnsets
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.policy import Box, Tuning
from tests.test_computer_use_cue_rechecks import BAR
from tests.test_computer_use_live_cadence import REGION, RULES, scheduler_fixture
from tests.test_computer_use_terminal_screen_invalidation import _sig


def _run_color_onsets_case(cut: int, lag: int | None, *, high_at: int = 1390, low_at: int = 1410, old_at: int = 1170):
    w, edges, tick = scheduler_fixture()
    w.scope.area = Box(x=0, y=0, width=48, height=24)
    rule1 = dict(RULES[0], region=Box(x=24, y=0, width=24, height=24), hold_ms=500, priority=2, priority_ms=240)
    p = Drive(view='pan', keys=[], cues=[rule1, dict(BAR, delay_ms=80, confirmations=1)])
    sensor = ColorOnsets(p.cues, 1.0)
    w.pending = (1, p)
    w.pending_source = (900, False)
    fired: list[tuple[int, list[int]]] = []

    def step(n: int):
        img = np.zeros((24, 48, 3), dtype=np.uint8)
        img[:, :18 if n < old_at or high_at <= n < low_at else 7, 1] = 255
        if n >= 1100:
            img[:, 24:, 1] = 255
        sensor.observe(img, n / 1000.0)
        if sensor.edges:
            fired.append((n, [x.index for x in sensor.edges]))
        tick(
            n / 1000.0,
            generation=1 if n < 1310 else 2,
            extra_edges=tuple(sensor.edges),
            levels=tuple(sensor.response_levels.items()),
            bars=tuple(sensor.levels.items()),
        )

    for n in (1000, 1100, 1170, 1220, 1240, 1260):
        step(n)
    w.pending = (2, Drive(view='pan', keys=['w'], cues=p.cues, review_ms=1400))
    w.pending_source = (1260, False)
    for n in (1310, 1370, 1390, 1410, 1430, 1455, 1470, 1495, 1510, 1550, 1590, 1610, 1660, 1710, 1750, 1790, 1890, 1990):
        step(n)
        if lag == n:
            w.retire_stale_actions_for_terminal_view(_sig(cut, cut / 1000.0, 1))
    summary = [(e['frame'], e.get('rechecked_from'), e['state'], dict(e['presses'])) for e in w.chunks.cue_events]
    return fired, summary, edges, w.awaiting_feedback_frame(1.99)


@pytest.mark.parametrize('lag', [1310, 1370, 1390])
def test_unpressed_terminal_retired_cue_releases_cooldown_for_fresh_crossing(lag: int):
    """When F1370 promoted cue is terminal-cancelled unpressed (lag 1370/1390), fresh F1410 crossing triggers immediately."""
    fired, summary, edges, waiting = _run_color_onsets_case(1240, lag)
    assert fired == [(1100, [0]), (1170, [1]), (1410, [1])]
    assert waiting is True
    assert summary[-1] == (1410, None, 'finished', {'d': 1})
    assert sum(1 for k, down in edges if k == 'd' and down) == 1
    if lag in (1370, 1390):
        assert (1370, 1170, 'cancelled', {}) in summary


def test_coalesced_before_confirmation_and_no_confirmation_and_pressed_cooldown_boundaries():
    """Preserve pre-confirmation coalescing, no-confirmation controls, immediate unpressed F1495, and pressed F1455 cooldown."""
    # Pre-confirmation coalescing at F1410 stays coalesced; confirmation afterwards never replays old edge.
    _, summary_1410, edges_1410, waiting_1410 = _run_color_onsets_case(1240, 1410)
    assert waiting_1410 is True
    assert summary_1410[-2:] == [(1370, 1170, 'cancelled', {}), (1410, None, 'coalesced', {})]
    assert ('d', True) not in edges_1410

    # No-confirmation control runs F1370 normally and coalesces F1410.
    _, summary_none, edges_none, _ = _run_color_onsets_case(1240, None)
    assert summary_none[-2:] == [(1370, 1170, 'finished', {'d': 1}), (1410, None, 'coalesced', {})]
    assert sum(1 for k, down in edges_none if k == 'd' and down) == 1

    # Later fresh crossing at F1495: unpressed cancellation at 1370 fires immediately at 1495 (not delayed to 1790).
    _, summary_1370_late, _, _ = _run_color_onsets_case(1240, 1370, high_at=1470, low_at=1495)
    assert summary_1370_late[-2:] == [(1370, 1170, 'cancelled', {}), (1495, None, 'finished', {'d': 1})]

    # Already-pressed cancellation at 1455 preserves real cooldown -> F1495 hits cooldown and rechecks at F1790.
    _, summary_1455_late, _, _ = _run_color_onsets_case(1240, 1455, high_at=1470, low_at=1495)
    assert summary_1455_late[-3:] == [
        (1370, 1170, 'cancelled', {'d': 1}),
        (1495, None, 'cooldown', {}),
        (1790, 1495, 'finished', {'d': 1}),
    ]


def test_unpressed_terminal_cancellation_restores_prior_real_cooldown_instead_of_clearing_history():
    """Restoring previous_cooldown_at preserves an earlier real press's cooldown while releasing only the unpressed slot."""
    w, edges, tick = scheduler_fixture()
    cue = dict(BAR, delay_ms=80, hold_ms=60, cooldown_ms=500, confirmations=1)
    p = Drive(view='pan', keys=[], cues=[cue])
    w.pending = (1, p)
    w.pending_source = (900, False)
    tick(1.0, generation=1, levels=((0, 0.7),), bars=((0, 0.7),))
    # Trigger #1 at 1.00? Use 1.10 and let it genuinely press at 1.18 (cooldown until 1.60).
    tick(1.10, 0, generation=1, levels=((0, 0.3),), bars=((0, 0.3),))
    tick(1.19, generation=1, levels=((0, 0.3),), bars=((0, 0.3),))
    tick(1.26, generation=1, levels=((0, 0.7),), bars=((0, 0.7),))
    assert ('d', True) in edges

    # Trigger #2 at 1.62 (after 1.60 cooldown) with delay_ms=80 (press at 1.70); cancel unpressed at 1.65.
    tick(1.62, 0, generation=1, levels=((0, 0.3),), bars=((0, 0.3),))
    w.pending = (2, Drive(view='pan', keys=['w'], cues=p.cues, review_ms=1400))
    w.pending_source = (1640, False)
    tick(1.64, generation=2, levels=((0, 0.3),), bars=((0, 0.3),))
    w.retire_stale_actions_for_terminal_view(_sig(1630, 1.63, 1))
    # Cooldown slot must be restored to 1.10 (NOT wiped to empty, and NOT stuck at 1.62).
    cid = p.cues[0].model_dump_json()
    assert w.chunks._last_reflex.get(cid) == pytest.approx(1.10)
    # Fresh crossing at 1.66 (>= 1.10 + 0.50 = 1.60) triggers immediately.
    tick(1.66, 0, generation=2, levels=((0, 0.3),), bars=((0, 0.3),))
    assert w.chunks.cue_events[-1]['state'] == 'active'


@pytest.mark.parametrize('kind', ['hit', 'threat'])
@pytest.mark.parametrize('first', ['none', 'unpressed', 'pressed'])
@pytest.mark.parametrize('when', ['active', 'pending', 'control'])
def test_eventless_hit_and_threat_reflexes_track_dispatched_press_and_release_unpressed_cooldown_only(
    kind: str, first: str, when: str,
):
    """Eventless hit/threat reflexes keep event=None, record real dispatched presses, and release only unpressed cooldowns."""
    w, edges, _ = scheduler_fixture()
    a = dict(steps=[dict(control='d', at_ms=40 if first == 'pressed' else 160, duration_ms=75)])
    w.reactions.config = CombatReflex(**(dict(on_hit='chunk', hit_chunk=a) if kind == 'hit' else dict(on_threat_flash=a)))
    w.pending = (1, Drive(view='pan', keys=[]))
    w.pending_source = (900, False)
    old = first != 'none'

    def step(n: int):
        w.clock = lambda: n / 1000.0
        s = _sig(n, n / 1000.0, 1 if n < 1310 else 2)
        status = int(old and n >= 1170) + int(n >= 1320)
        s = replace(
            s,
            match=replace(
                s.match,
                status_revision=status if kind == 'hit' else 0,
                threat_flash=(kind == 'threat' and ((old and n == 1170) or n == 1320)),
            ),
        )
        w.tick(s, 1, Tuning(), lambda: False)

    for n in (1000, 1170, 1218, 1240, 1260):
        step(n)
    before = w.chunks.reflex
    assert (before is not None) is old
    if before is not None:
        assert before.event is None
        assert before.has_dispatched_press is (first == 'pressed')
    assert (('d', True) in edges) is (first == 'pressed')

    w.review_snapshot(1.26)
    w.pending = (2, Drive(view='pan', keys=['w'], review_ms=1400))
    w.pending_source = (1260, False)
    cutoff = _sig(1240, 1.24, 1)
    if when == 'pending':
        w.retire_stale_actions_for_terminal_view(cutoff)
        assert w.visual.history[-1]['kind'] == 'prior_terminal_view' and w.visual.history[-1]['urgent'] is False
    step(1310)
    if when == 'active':
        w.retire_stale_actions_for_terminal_view(cutoff)
        assert w.visual.history[-1]['kind'] == 'prior_terminal_view' and w.visual.history[-1]['urgent'] is False

    idx = len(edges)
    for n in range(1320, 1950, 8):
        step(n)
    assert w.generation == 2 and w.policy_source_frame == 1260 and w.down == {'w'}
    assert (w.reactions.hit_events if kind == 'hit' else w.reactions.threat_events) == int(old) + 1

    expect_after_d = (first != 'pressed')
    assert (('d', True) in edges[idx:]) is expect_after_d
    if first == 'unpressed' and when in ('pending', 'active'):
        assert w.chunks.reflex_triggers == 2


def test_eventless_shared_press_and_watch_reflex_cooldown_boundaries_preserved():
    """Shared eventless presses set has_dispatched_press=True; watch_reflex preserves 150ms cooldown at F1319/1320/1321."""
    # 1) Shared press between drive.keys=['d'] and eventless hit_reflex sets has_dispatched_press=True.
    ws, edges_s, _ = scheduler_fixture()
    ws.reactions.config = CombatReflex(
        on_hit='chunk',
        hit_chunk=dict(steps=[dict(control='d', at_ms=0, duration_ms=75)], preempt_movement=False),
    )
    ws.pending = (1, Drive(view='pan', keys=['d']))
    ws.pending_source = (900, False)
    ws.clock = lambda: 1.17
    sig = _sig(1170, 1.17, 1)
    sig = replace(sig, match=replace(sig.match, status_revision=1))
    ws.tick(sig, 1, Tuning(), lambda: False)
    assert ws.chunks.reflex is not None and ws.chunks.reflex.event is None
    assert ws.chunks.reflex.has_dispatched_press is True and ('d', True) in edges_s

    # 2) watch_reflex: F1170 immediate press (hold_ms=260), G2 F1260 reuses watch, F1290 retires old -> F1319 blocked, F1320/1321 fire.
    watch = dict(region=REGION, control='d', hold_ms=260, settle_ms=0, threshold=0.12)
    for when in ('pending', 'active'):
        for new_at, expect_fire in ((1319, False), (1320, True), (1321, True)):
            w, edges, _ = scheduler_fixture()
            w.pending = (1, Drive(view='pan', keys=[], watch=watch))
            w.pending_source = (900, False)

            def step(n: int, trig: bool = False, gen: int = 1):
                w.clock = lambda: n / 1000.0
                s = _sig(n, n / 1000.0, gen)
                s = replace(s, match=replace(s.match, watch_triggered=trig))
                w.tick(s, 1, Tuning(), lambda: False)

            step(1000, False, 1)
            step(1170, True, 1)
            before = w.chunks.reflex
            assert before is not None and before.reason == 'watch_reflex' and before.event is None
            assert before.has_dispatched_press is True
            w.pending = (2, Drive(view='pan', keys=['w'], watch=watch, review_ms=1400))
            w.pending_source = (1260, False)
            cutoff = _sig(1240, 1.24, 1)
            if when == 'pending':
                w.retire_stale_actions_for_terminal_view(cutoff)
            step(1290, False, 2)
            if when == 'active':
                w.retire_stale_actions_for_terminal_view(cutoff)
            step(1300, False, 2)
            idx = len(edges)
            step(new_at, True, 2)
            step(new_at + 20, False, 2)
            assert (('d', True) in edges[idx:]) is expect_fire
