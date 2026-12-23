"""Offline regression tests for continuous wayfinding memory, directed route dedup, and route origins."""
from __future__ import annotations

import numpy as np
import pytest

from src.computer_use.fast_actor.learning.mission_evidence import MissionEvidence
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.progress import EffectReview, ProgressLedger
from src.computer_use.fast_actor.route_memory import RouteMemory, RouteView


HUMAN_MOVE = dict(
    incomplete=False,
    frame_ms=2000,
    through_ms=2000,
    actions=[dict(control='w', duration_ms=400, at_ms=1600, continued=False, held=False)],
)


def _route(seed: int, *, controls=(('w', 0, 420),)) -> RouteView:
    pixels = np.random.default_rng(seed).integers(0, 256, (180, 320, 3), dtype=np.uint8)
    return RouteView.capture(pixels, dict(movement_ms=list(controls), relative_counts=(0, 0)))


def _obs(ledger: ProgressLedger, idx: int, controls=('w',), *, seed: int | None = None,
         player: dict | None = None, data: str | None = None):
    pic = idx if seed is None else seed
    return ledger.observe(
        1, idx, ('view', 'image/jpeg', data or f'pic-{idx}'), controls, True,
        route=_route(pic), player_actions=player,
    )


def _rev(place: str, effect: str = 'crossed', goal_progress: str = 'advances_goal',
         affected_subject: str = 'route_or_stage', *, revisit: int | None = None,
         evidence: str = 'visible transition', milestone: str | None = None) -> EffectReview:
    return EffectReview(
        place=place, revisit=revisit, effect=effect,
        goal_progress=goal_progress, affected_subject=affected_subject,
        limitation='', evidence=evidence,
        milestone=f'reached {place}' if milestone is None else milestone, note='',
    )


def test_same_node_crossed_never_creates_arrival_route_or_false_return_segment():
    """Same-node motion (even if labeled crossed+route_or_stage) never creates arrivals or false return segments."""
    now = [0.0]
    ledger = ProgressLedger(30, clock=lambda: now[0], prior_landmarks=('Inner room', 'Porch', 'Stairs'))
    ledger.routes = RouteMemory()
    mission = MissionEvidence(None)

    _obs(ledger, 54, ())
    # 55: view_only in prior landmark -1 ('Inner room') confirms verified origin for view 55.
    now[0] = 2.0
    ledger.record(_obs(ledger, 55, ('move_relative',)), _rev(
        'Inner room (doorway)', 'view_only', 'neutral', 'unrelated_or_view', revisit=-1, evidence='turned to door', milestone='',
    ))
    mission.record(ledger.history[-1], None)

    # 56: same-node crossed (-1 -> -1) must stay in raw history without observed_passage or route memory.
    now[0] = 5.0
    ledger.record(_obs(ledger, 56, ('w',)), _rev(
        'Inner room (doorway)', 'crossed', 'neutral', 'route_or_stage', revisit=-1, evidence='stepped inside room', milestone='',
    ))
    mission.record(ledger.history[-1], None)
    assert ledger.history[-1]['from_node'] == -1 and ledger.history[-1]['to_node'] == -1
    assert 'observed_passage' not in ledger.history[-1]
    assert ledger.recorded_routes == 0

    # 57: real crossing (-1 -> -2) preserves verified origin from view 56 and records passage without renewing clock.
    now[0] = 10.0
    ledger.record(_obs(ledger, 57, ('w',)), _rev(
        'Porch', 'crossed', 'neutral', 'route_or_stage', revisit=-2, evidence='crossed threshold onto porch', milestone='',
    ))
    mission.record(ledger.history[-1], None)
    ev57 = ledger.history[-1]
    assert ev57['from_place'] == 'Inner room (doorway)' and ev57['observed_passage'] is True and ev57['credited'] is False

    # 58: same-node repeat (-2 -> -2) copying view 57's evidence must NOT create a return_segment or overwrite #57.
    now[0] = 15.0
    ledger.record(_obs(ledger, 58, ('w',)), _rev(
        'Porch', 'crossed', 'neutral', 'route_or_stage', revisit=-2, evidence='crossed threshold onto porch', milestone='',
    ))
    mission.record(ledger.history[-1], None)
    assert 'observed_passage' not in ledger.history[-1]
    assert ledger.recorded_routes == 1

    # 59: real crossing (-2 -> -3) keeps verified origin 'Porch' from view 58.
    now[0] = 20.0
    ledger.record(_obs(ledger, 59, ('w',)), _rev(
        'Stairs', 'crossed', 'neutral', 'route_or_stage', revisit=-3, evidence='entered stairs from porch', milestone='',
    ))
    mission.record(ledger.history[-1], None)
    assert ledger.history[-1]['from_place'] == 'Porch' and ledger.history[-1]['observed_passage'] is True

    facts = mission.snapshot()
    assert [t['after'] for t in facts.traversals] == [57, 59]
    assert [a['view'] for a in facts.path['arrivals']] == [57, 59]
    assert 'return_segment' not in facts.path
    assert ledger.report()['credited_count'] == 0
    now[0] = 30.0
    assert ledger.is_set() is True

    # Export + reload preserves the entire forward chain Inner room (doorway) -> Porch -> Stairs.
    reloaded = RouteMemory()
    reloaded.import_records(ledger.routes.export_records())
    assert [e['to_place'] for e in reloaded.outgoing('Inner room (doorway)')] == ['Porch']
    assert reloaded.path_guidance('Inner room (doorway)')['path'] == ['Inner room (doorway)', 'Porch', 'Stairs']


@pytest.mark.parametrize('who', ['actor', 'mixed', 'player'])
def test_real_revisit_loop_and_contextual_travel_and_return_landmark_stay_intact(who):
    """Real A->B->A revisits, contextual travel, and distinct-node same-name places remain preserved."""
    ledger = ProgressLedger(30)
    ledger.routes = RouteMemory()
    mission = MissionEvidence(None)
    player = HUMAN_MOVE if who in ('mixed', 'player') else None
    controls = () if who == 'player' else ('w',)

    _obs(ledger, 1, ())
    for idx, (place, direction, rev) in enumerate(
        [('A', 'advances_goal', None), ('B', 'advances_goal', None), ('A', 'neutral', 2)], start=2,
    ):
        pair = _obs(ledger, idx, controls, player=player)
        mission.observe(idx, controls, player, assisted=bool(player))
        ledger.record(pair, _rev(place, 'crossed', direction, 'route_or_stage', revisit=rev))
        mission.record(ledger.history[-1], None)

    assert [e['credited'] for e in ledger.history] == [True, True, False]
    assert [a['node'] for a in mission.snapshot().path['return_segment']] == [2, 3, 2]
    assert ledger.report()['credited_count'] == 2

    # Contextual travel ('space') to a distinct node still credits & records passage.
    ctx_ledger = ProgressLedger(30)
    _obs(ctx_ledger, 1, ())
    ctx_ledger.record(_obs(ctx_ledger, 2, ('space',)), _rev('Upper ledge', 'crossed', 'advances_goal', 'route_or_stage'))
    assert ctx_ledger.history[-1]['credited'] is True and ctx_ledger.history[-1]['observed_passage'] is True

    # Same-node return_landmark does NOT satisfy returned, while real cross-node arrival DOES.
    ret_ledger = ProgressLedger(30, prior_landmarks=('Hall', 'Shrine'), return_landmark='Shrine')
    _obs(ret_ledger, 1, ())
    ret_ledger.record(_obs(ret_ledger, 2, ('w',)), _rev('Shrine', 'view_only', 'neutral', 'unrelated_or_view', revisit=-2, milestone=''))
    ret_ledger.record(_obs(ret_ledger, 3, ('w',)), _rev('Shrine', 'crossed', 'advances_goal', 'route_or_stage', revisit=-2))
    assert ret_ledger.returned is False and 'observed_passage' not in ret_ledger.history[-1]
    ret_ledger.record(_obs(ret_ledger, 4, ('w',)), _rev('Hall', 'crossed', 'neutral', 'route_or_stage', revisit=-1, milestone=''))
    ret_ledger.record(_obs(ret_ledger, 5, ('w',)), _rev('Shrine', 'crossed', 'advances_goal', 'route_or_stage', revisit=-2))
    assert ret_ledger.returned is True and ret_ledger.history[-1]['credited'] is True


@pytest.mark.parametrize('who,outcome', [
    ('actor', 'crossed'), ('mixed', 'crossed'), ('player', 'crossed'), ('actor', 'obstructed'),
])
def test_route_memory_directed_identity_preserves_distinct_origins_and_is_idempotent(who, outcome):
    """Export, batch import, and incremental import preserve distinct origins sharing destination/evidence."""
    sources = ('West court', 'East lane')
    memory = RouteMemory()
    singles = []
    player = HUMAN_MOVE if who in ('mixed', 'player') else None
    controls = () if who == 'player' else ('w',)

    for s_idx, start in enumerate(sources):
        ledger = ProgressLedger(None)
        ledger.routes = memory
        _obs(ledger, 1, (), seed=10 * s_idx + 1)
        ledger.record(_obs(ledger, 2, controls, seed=10 * s_idx + 2, player=player),
                      _rev(start, 'crossed', 'advances_goal', 'route_or_stage', evidence=f'entered {start}'))
        target = (
            _rev('Gate', 'crossed', 'advances_goal', 'route_or_stage', evidence='Reached gate')
            if outcome == 'crossed'
            else _rev('Gate', 'obstructed', 'neutral', 'unrelated_or_view', evidence='Gate is closed', milestone='')
        )
        ledger.record(_obs(ledger, 3, controls, seed=10 * s_idx + 3, player=player), target)
        singles.append(next(r for r in memory.export_records() if r.from_place == start))

    def outgoing_map(mem: RouteMemory) -> dict[str, list[str]]:
        return {o: [x['to_place'] for x in mem.outgoing(o)] for o in sources}

    expected = {'West court': ['Gate'], 'East lane': ['Gate']}
    assert outgoing_map(memory) == expected

    reloaded = RouteMemory()
    reloaded.import_records(memory.export_records())
    assert outgoing_map(reloaded) == expected

    together = RouteMemory()
    assert together.import_records(singles) == 2
    assert outgoing_map(together) == expected

    incremental = RouteMemory()
    for row in singles:
        assert incremental.import_records([row]) == 1
    assert outgoing_map(incremental) == expected
    # Re-importing identical directed routes is strictly idempotent.
    assert incremental.import_records(singles) == 0


def test_route_memory_keeps_opposite_outcomes_attributions_and_long_origin_idempotency():
    """Opposite outcomes, distinct attributions, and >120-char origins stay distinct and idempotent."""
    memory = RouteMemory()
    origin = 'North archway corridor'

    # Record crossed (agent), obstructed (agent), and crossed (player) for the same origin -> destination.
    for idx, (eff, player, ev) in enumerate([
        ('crossed', None, 'same evidence'),
        ('obstructed', None, 'same evidence'),
        ('crossed', HUMAN_MOVE, 'same evidence'),
    ], start=1):
        ledger = ProgressLedger(None)
        ledger.routes = memory
        _obs(ledger, 1, (), seed=30 + idx)
        controls = () if player else ('w',)
        ledger.record(_obs(ledger, 2, controls, seed=40 + idx, player=player),
                      _rev(origin, 'crossed', 'advances_goal', 'route_or_stage', evidence=f'arrived {idx}'))
        sub = 'route_or_stage' if eff == 'crossed' else 'unrelated_or_view'
        gp = 'advances_goal' if eff == 'crossed' else 'neutral'
        ledger.record(_obs(ledger, 3, controls, seed=50 + idx, player=player),
                      _rev('Keep', eff, gp, sub, evidence=ev, milestone='' if eff == 'obstructed' else 'kept'))

    exported = memory.export_records()
    to_keep = [(r.from_place, r.place, r.outcome, r.attribution) for r in exported if r.place == 'Keep']
    assert len(to_keep) == 3
    assert set(to_keep) == {
        (origin, 'Keep', 'crossed', 'agent'),
        (origin, 'Keep', 'obstructed', 'agent'),
        (origin, 'Keep', 'crossed', 'player'),
    }
    assert memory.import_records(exported) == 0

    # Direct RouteMemory record with >120-char origin remains idempotent across export -> re-import.
    long_origin = 'X' * 130
    assert memory.record(
        _route(71), _route(72),
        dict(measuring=False, live=True, input_at=2, after=2, effect='crossed', credited=True,
             evidence='long origin crossing', place='Tower', from_place=long_origin, controls=('w',)),
    )
    exported_long = memory.export_records()
    assert any(r.from_place == long_origin[:120] and r.place == 'Tower' for r in exported_long)
    assert memory.import_records(exported_long) == 0


@pytest.mark.parametrize('eff,direction,subject,who', [
    ('crossed', 'matches_requested_check', 'self_only', 'actor'),
    ('crossed', 'advances_goal', 'goal_target', 'actor'),
    ('objective_changed', 'matches_requested_check', 'self_only', 'actor'),
    ('verified_action', 'matches_requested_check', 'self_only', 'actor'),
    ('view_only', 'neutral', 'unclear', 'player'),
    ('view_only', 'neutral', 'unrelated_or_view', 'mixed'),
])
def test_non_route_intermediate_state_never_becomes_next_from_place_or_prior_landmark(
    eff, direction, subject, who,
):
    """Courtyard -> Status panel (non-route) -> Bridge must never export Status panel->Bridge or fabricate Courtyard->Bridge."""
    ledger = ProgressLedger(30)
    ledger.routes = RouteMemory()
    _obs(ledger, 1, ())
    ledger.record(_obs(ledger, 2, ('w',)), _rev('Courtyard', 'crossed', 'advances_goal', 'route_or_stage'))

    player = HUMAN_MOVE if who in ('mixed', 'player') else None
    controls = () if who == 'player' else (('w',) if eff in ('crossed', 'view_only') else ('e',))
    ledger.record(
        _obs(ledger, 3, controls, player=player),
        _rev('Status panel', eff, direction, subject, evidence='Panel status updated'),
    )
    ledger.record(_obs(ledger, 4, ('w',)), _rev('Bridge', 'crossed', 'advances_goal', 'route_or_stage'))

    bridge_ev = ledger.history[-1]
    assert bridge_ev['from_place'] is None
    assert bridge_ev['credited'] is True and bridge_ev['observed_passage'] is True
    assert ledger.history[1]['place'] == 'Status panel'  # Raw observation history stays intact.

    loaded = RouteMemory()
    loaded.import_records(ledger.routes.export_records())
    assert 'Status panel' not in loaded.known_places()
    assert loaded.path_guidance('Status panel') is None
    assert [(r.from_place, r.place) for r in loaded.export_records()] == [(None, 'Bridge'), (None, 'Courtyard')]

    story = Strategy()
    story.remember(ledger.report())
    next_run = ProgressLedger(30)
    next_run.include_landmarks(story.places)
    next_run.include_landmarks(loaded.known_places())
    assert 'Status panel' not in next_run.prior
    assert set(next_run.prior) == {'Courtyard', 'Bridge'}


def test_unreviewed_gap_and_setback_revisit_do_not_fabricate_origin_while_grounded_views_do():
    """Verify before-index alignment, setback isolation, and grounded view/player origin preservation."""
    # 1. Unreviewed gap between obs 2 ('Courtyard') and obs 4 ('Bridge', before=3): must NOT jump back to Courtyard.
    gap = ProgressLedger(30)
    gap.routes = RouteMemory()
    _obs(gap, 1, ())
    gap.record(_obs(gap, 2, ('w',)), _rev('Courtyard', 'crossed', 'advances_goal', 'route_or_stage'))
    _obs(gap, 3, ('w',))  # Observed but never reviewed.
    gap.record(_obs(gap, 4, ('w',)), _rev('Bridge', 'crossed', 'advances_goal', 'route_or_stage'))
    assert gap.history[-1]['from_place'] is None

    # 2. Setback/self_only citing a prior landmark node does NOT pass its UI place name as next from_place.
    setback = ProgressLedger(30, prior_landmarks=('Courtyard',))
    setback.routes = RouteMemory()
    _obs(setback, 1, ())
    setback.record(_obs(setback, 2, ()), _rev(
        'Defeat overlay', 'objective_changed', 'setback_or_reset', 'self_only', revisit=-1, milestone='',
    ))
    setback.record(_obs(setback, 3, ('w',)), _rev('Bridge', 'crossed', 'advances_goal', 'route_or_stage'))
    assert setback.history[-1]['from_place'] is None

    # 3. Grounded player-guided view_only relocation DOES establish a verified origin for the following crossing.
    guided = ProgressLedger(30)
    guided.routes = RouteMemory()
    _obs(guided, 1, ())
    guided.record(
        _obs(guided, 2, (), player=HUMAN_MOVE),
        _rev('Alley', 'view_only', 'neutral', 'route_or_stage', evidence='player moved into alley', milestone=''),
    )
    guided.record(_obs(guided, 3, ('w',)), _rev('Square', 'crossed', 'advances_goal', 'route_or_stage'))
    assert guided.history[-1]['from_place'] == 'Alley'
    assert [e['to_place'] for e in guided.routes.outgoing('Alley')] == ['Square']
