"""Offline positive/negative tests for goal-progress attribution and route/memory gating."""
from __future__ import annotations

import numpy as np
import pytest

from src.computer_use.fast_actor.learning.mission_evidence import MissionEvidence, TrackedObjective
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.progress import EffectReview, ProgressLedger
from src.computer_use.fast_actor.progress_attribution import evaluate_progress_attribution
from src.computer_use.fast_actor.route_memory import RouteMemory, RouteView


def _obs(ledger: ProgressLedger, index: int, controls=(), *, scope=(1,), live: bool = True,
         measuring: bool = False, route: RouteView | None = None,
         player_actions: dict | None = None, data: str | None = None):
    return ledger.observe(
        scope,
        index,
        ('view', 'image/jpeg', data or f'frame-{index}'),
        controls,
        live,
        measuring=measuring,
        route=route,
        player_actions=player_actions,
    )


def _route(seed: int = 1, controls: tuple[tuple[str, int, int], ...] = (('w', 0, 900),)) -> RouteView:
    pixels = np.random.default_rng(seed).integers(256, size=(180, 320, 3), dtype=np.uint8)
    return RouteView.capture(pixels, dict(movement_ms=list(controls), relative_counts=(0, 0)))


def _review(
    *,
    effect: str,
    goal_progress: str,
    affected_subject: str,
    place: str = 'stone terrace',
    revisit: int | None = None,
    evidence: str = 'visible state delta',
    milestone: str = 'candidate milestone',
    limitation: str = '',
    note: str = '',
) -> EffectReview:
    return EffectReview(
        place=place,
        revisit=revisit,
        effect=effect,
        goal_progress=goal_progress,
        affected_subject=affected_subject,
        limitation=limitation,
        evidence=evidence,
        milestone=milestone,
        note=note,
    )


def test_r198_defeat_and_self_damage_never_credit_or_delay_no_progress_deadline():
    """R198 obs 46 (defeat) and obs 129 (self-damage) stay in history/context/mission without credit."""
    now = [0.0]
    ledger = ProgressLedger(30, clock=lambda: now[0])
    facts = MissionEvidence(TrackedObjective(title='Clear stage', step='Defeat boss', marker='HUD'))
    _obs(ledger, 7)

    now[0] = 5.0
    ledger.record(
        _obs(ledger, 8, ('w',)),
        _review(
            effect='crossed',
            goal_progress='advances_goal',
            affected_subject='route_or_stage',
            place='stone stairs',
            evidence='crossed past crates onto stairs',
            milestone='climbed onto stone stairs',
            limitation='sealed door on left',
        ),
    )
    facts.record(ledger.history[-1], None)
    assert ledger.last_verified == {'index': 8, 'milestone': 'climbed onto stone stairs'}
    assert 'credit_denied' not in ledger.context()['transitions'][-1]

    # Obs 46 (R198): passive defeat labeled objective_changed -> setback_or_reset / self_only.
    now[0] = 20.0
    ledger.record(
        _obs(ledger, 46, ()),
        _review(
            effect='objective_changed',
            goal_progress='setback_or_reset',
            affected_subject='self_only',
            place='boss terrace',
            evidence='screen turned black showing defeat text',
            milestone='defeated in combat',
        ),
    )
    facts.record(ledger.history[-1], None)
    ev46 = ledger.history[-1]
    assert ev46['credited'] is False and ev46['credit_denied'] == 'setback_or_reset' and ev46['milestone'] == ''
    assert ledger.context()['transitions'][-1]['credit_denied'] == 'setback_or_reset'
    assert facts.snapshot().outcomes[-1]['credit_denied'] == 'setback_or_reset'
    assert ledger.report()['confirmed_results'] == []
    assert [p['after'] for p in ledger.report()['passages']] == [8]
    assert ledger.last_verified == {'index': 8, 'milestone': 'climbed onto stone stairs'}
    assert ledger.unproductive == 1 and 'earlier_limitations' in ledger.context()
    assert facts.snapshot().target is not None and facts.snapshot().target.title == 'Clear stage'

    # Obs 129 (R198): player self-damage labeled verified_action -> setback_or_reset / self_only.
    now[0] = 30.0
    ledger.record(
        _obs(ledger, 129, ('shift', 's', 'a')),
        _review(
            effect='verified_action',
            goal_progress='setback_or_reset',
            affected_subject='self_only',
            place='stair foot',
            evidence='actor knocked down with own resource bar reduced',
            milestone='actor took damage at stair foot',
        ),
    )
    facts.record(ledger.history[-1], None)
    assert ledger.history[-1]['credited'] is False
    assert ledger.history[-1]['credit_denied'] == 'setback_or_reset'
    assert ledger.context()['transitions'][-1]['credit_denied'] == 'setback_or_reset'
    assert facts.snapshot().outcomes[-1]['credit_denied'] == 'setback_or_reset'
    assert ledger.unproductive == 2

    # Inactivity clock expires at t=35.0 (30s after obs 8), unaffected by obs 46 or obs 129.
    now[0] = 35.0
    assert ledger.seconds_since_progress() == pytest.approx(30.0) and ledger.is_set() is True

    strategy = Strategy()
    strategy.remember(ledger.report())
    assert list(strategy.objectives) == [] and list(strategy.places) == ['stone stairs']


@pytest.mark.parametrize(
    'effect,controls,goal_progress,affected_subject,expected_denial',
    [
        # R195 obs 22: weapon swing + unattributed splash (ambiguous target).
        ('verified_action', ('mouse_left', 'w'), 'unclear', 'unclear', 'unclear_goal_progress'),
        ('verified_action', ('mouse_left', 'w'), 'advances_goal', 'unclear', 'unclear_affected_subject'),
        ('verified_action', ('mouse_left',), 'matches_requested_check', 'unclear', 'unclear_affected_subject'),
        # Non-route crossed subjects (including matches_requested_check+self_only and advances_goal+goal_target).
        ('crossed', ('w',), 'matches_requested_check', 'self_only', 'non_route_crossing_subject'),
        ('crossed', ('w',), 'advances_goal', 'goal_target', 'non_route_crossing_subject'),
        ('crossed', ('w',), 'matches_requested_check', 'goal_target', 'non_route_crossing_subject'),
        ('crossed', ('w',), 'advances_goal', 'self_only', 'non_route_crossing_subject'),
        # Defense-in-depth: advances_goal with self_only is rejected on verified_action and objective_changed.
        ('verified_action', ('shift',), 'advances_goal', 'self_only', 'self_only_not_requested'),
        ('objective_changed', (), 'advances_goal', 'self_only', 'self_only_not_requested'),
        # R181 obs 59 style neutral defensive survival on a clear-stage goal.
        ('verified_action', ('ctrl',), 'neutral', 'self_only', 'non_advancing_goal_progress'),
        # Unrelated UI/view flicker never earns credit.
        ('verified_action', ('e',), 'advances_goal', 'unrelated_or_view', 'unrelated_or_view_subject'),
        ('verified_action', ('e',), 'matches_requested_check', 'unrelated_or_view', 'unrelated_or_view_subject'),
        # Reset/regression crossing never earns credit.
        ('crossed', ('w',), 'setback_or_reset', 'route_or_stage', 'setback_or_reset'),
    ],
)
def test_negative_attribution_matrix_blocks_credit_and_preserves_history(
    effect, controls, goal_progress, affected_subject, expected_denial,
):
    now = [0.0]
    ledger = ProgressLedger(30, clock=lambda: now[0])
    facts = MissionEvidence(None)
    _obs(ledger, 1)
    now[0] = 20.0
    ledger.record(
        _obs(ledger, 2, controls),
        _review(
            effect=effect,
            goal_progress=goal_progress,
            affected_subject=affected_subject,
            evidence='observed transition',
            milestone='should not credit',
        ),
    )
    ev = ledger.history[-1]
    facts.record(ev, None)
    assert ev['credited'] is False and ev['credit_denied'] == expected_denial and ev['milestone'] == ''
    assert ledger.context()['transitions'][-1]['credit_denied'] == expected_denial
    assert facts.snapshot().outcomes[-1]['credit_denied'] == expected_denial
    assert ledger.last_verified is None and ledger.report()['confirmed_results'] == []
    now[0] = 30.0
    assert ledger.is_set() is True


def test_respawn_reset_and_voluntary_revisit_and_return_landmark_boundaries():
    """Respawn/reset/self_only never satisfy return_landmark or RouteMemory; real return & voluntary revisit still work."""
    now = [0.0]
    ledger = ProgressLedger(30, clock=lambda: now[0], prior_landmarks=('hall', 'shrine'), return_landmark='shrine')
    ledger.routes = RouteMemory()
    facts = MissionEvidence(None)
    a, b = _route(1), _route(2)
    _obs(ledger, 1, (), route=a)

    # 1. Respawn at return_landmark (-2) -> blocked from credit, return, and observed_passage.
    now[0] = 5.0
    ledger.record(
        _obs(ledger, 2, ('w',), route=b),
        _review(effect='crossed', goal_progress='setback_or_reset', affected_subject='route_or_stage',
                place='shrine', revisit=-2, evidence='respawned at shrine', milestone='back at shrine'),
    )
    facts.record(ledger.history[-1], None)
    assert ledger.history[-1]['credited'] is False and 'observed_passage' not in ledger.history[-1]
    assert ledger.report()['returned'] is False and ledger.report()['recorded_routes'] == 0

    # 2. Voluntary physical revisit to 'hall' (-1) -> observed_passage=True, RouteMemory recorded, clock NOT renewed.
    now[0] = 15.0
    ledger.record(
        _obs(ledger, 3, ('w',), route=b),
        _review(effect='crossed', goal_progress='neutral', affected_subject='route_or_stage',
                place='hall', revisit=-1, evidence='walked back into known hall', milestone=''),
    )
    facts.record(ledger.history[-1], None)
    assert ledger.history[-1]['credited'] is False and ledger.history[-1]['observed_passage'] is True
    assert ledger.report()['recorded_routes'] == 1 and ledger.seconds_since_progress() == pytest.approx(15.0)

    # 3. Genuine return_landmark arrival ('shrine', -2) with route_or_stage -> credited & returned.
    now[0] = 20.0
    ledger.record(
        _obs(ledger, 4, ('w',), route=b),
        _review(effect='crossed', goal_progress='advances_goal', affected_subject='route_or_stage',
                place='shrine', revisit=-2, evidence='walked back into shrine', milestone='returned to shrine'),
    )
    facts.record(ledger.history[-1], None)
    assert ledger.history[-1]['credited'] is True and ledger.report()['returned'] is True
    assert ledger.seconds_since_progress() == pytest.approx(0.0)


def test_positive_progression_target_depletion_explicit_checks_and_desktop_parity():
    """Preserve crossing, forward stage, target depletion, explicit failure/hit checks, and desktop parity."""
    now = [0.0]
    ledger = ProgressLedger(30, clock=lambda: now[0])
    _obs(ledger, 1)

    now[0] = 4.0
    ledger.record(
        _obs(ledger, 2, ('w',)),
        _review(effect='crossed', goal_progress='advances_goal', affected_subject='route_or_stage',
                place='courtyard', evidence='crossed gate into courtyard', milestone='reached courtyard'),
    )
    now[0] = 8.0
    ledger.record(
        _obs(ledger, 3, ('w', 'a')),
        _review(effect='objective_changed', goal_progress='advances_goal', affected_subject='route_or_stage',
                place='arena', evidence='encounter stage started', milestone='entered arena'),
    )
    now[0] = 12.0
    ledger.record(
        _obs(ledger, 4, ('mouse_left',)),
        _review(effect='verified_action', goal_progress='advances_goal', affected_subject='goal_target',
                place='arena', evidence='opponent bar visibly dropped', milestone='target bar reduced'),
    )
    now[0] = 16.0
    ledger.record_depletion(dict(before=1.0, after=0.82))
    now[0] = 20.0
    ledger.record(
        _obs(ledger, 5, (), measuring=True),
        _review(effect='objective_changed', goal_progress='setback_or_reset', affected_subject='self_only',
                place='arena', evidence='defeat overlay appeared during combat', milestone='defeat'),
    )
    assert ledger.history[-1]['credited'] is False
    assert ledger.report()['credited_count'] == 4
    assert [p['place'] for p in ledger.report()['passages']] == ['courtyard', 'arena']

    # Explicit live self-check goal (verified_action + objective_changed with matches_requested_check + self_only).
    check_ledger = ProgressLedger(30, clock=lambda: now[0])
    _obs(check_ledger, 1)
    check_ledger.record(
        _obs(check_ledger, 2, ('ctrl',)),
        _review(effect='verified_action', goal_progress='matches_requested_check', affected_subject='self_only',
                place='yard', evidence='requested test hit showed damage feedback', milestone='hit feedback checked'),
    )
    check_ledger.record(
        _obs(check_ledger, 3, ()),
        _review(effect='objective_changed', goal_progress='matches_requested_check', affected_subject='self_only',
                place='yard', evidence='requested defeat screen appeared', milestone='defeat screen checked'),
    )
    assert [r['milestone'] for r in check_ledger.report()['confirmed_results']] == [
        'hit feedback checked', 'defeat screen checked',
    ]
    assert check_ledger.report()['passages'] == []
    strat = Strategy()
    strat.remember(check_ledger.report())
    assert list(strat.places) == [] and len(strat.objectives) == 2

    # Legacy history-only fallback in Strategy.remember also excludes self_only objective_changed from places.
    legacy = Strategy()
    legacy.remember(dict(history=check_ledger.report()['history']))
    assert list(legacy.places) == []

    # Plain desktop (live=False): blocks errors/unclear, credits valid saves and explicit error-check goals.
    desk = ProgressLedger(30, clock=lambda: now[0])
    _obs(desk, 1, (), live=False)
    desk.record(
        _obs(desk, 2, ('click',), live=False),
        _review(effect='verified_action', goal_progress='setback_or_reset', affected_subject='goal_target',
                place='form', evidence='submission failed banner', milestone='submit failed'),
    )
    desk.record(
        _obs(desk, 3, ('click',), live=False),
        _review(effect='verified_action', goal_progress='advances_goal', affected_subject='goal_target',
                place='form', evidence='Order #402 saved', milestone='order saved'),
    )
    desk.record(
        _obs(desk, 4, ('click',), live=False),
        _review(effect='verified_action', goal_progress='matches_requested_check', affected_subject='goal_target',
                place='form', evidence='requested validation modal shown', milestone='validation modal verified'),
    )
    assert [r['milestone'] for r in desk.report()['confirmed_results']] == ['order saved', 'validation modal verified']

    # Non-creditable effects stay uncredited without credit_denied, while flagging setbacks.
    maint = evaluate_progress_attribution(effect='maintenance', goal_progress='setback_or_reset', affected_subject='self_only')
    assert maint.credit_eligible is False and maint.denial_reason is None and maint.is_setback is True and not maint.records_passage
