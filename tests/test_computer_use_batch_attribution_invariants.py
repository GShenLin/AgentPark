"""Pure synthetic regressions for batch study linking, contested forecasts/losses, duplicates, and alarm attribution."""
from __future__ import annotations

from dataclasses import replace

import cv2
import numpy as np

from src.computer_use.fast_actor.learning.motor_learning import MotorMemory
from src.computer_use.fast_actor.learning.recording import Clip, Edge, Sample
from src.computer_use.fast_actor.learning.replay import fingerprint
from src.computer_use.fast_actor.learning.strike_attribution import attribute_strike_batch
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.move_clock import Forecast, GuardPlan, Move, Strike
from src.computer_use.realtime.phase_match import NamedView, Study, View
from src.computer_use.realtime.replay_kernel import propose_timing
from src.computer_use.realtime.resource_signal import ResourceHistory
from src.computer_use.realtime.trajectory import Motion

_PLAN = GuardPlan(control='q', companion='e', hold_ms=130, earliest_ms=210, latest_ms=10)


def _seed_move(move_id: int, source: str = 'prior_clip:track:1:1') -> Move:
    view = NamedView(
        subject=1, anchor=1, lead_ms=118, span_ms=120, poses='15' * 600,
        threshold=0.28, margin=0.15, source=source, verified=False,
    )
    return Move(
        number=move_id, name=f'move_{move_id}', prefixes=[], views=[view],
        residuals=[99, 51], recent_outcomes=[True, True, False, False, False], rejected=3,
    )


def _strike(move: int | None, windup: int, contact: int, *, outcome: str = 'hit') -> Strike:
    return Strike(
        move=move, name='synthetic_attack', windup=windup, contact=contact,
        box=dict(left=250, top=100, right=780, bottom=890),
        outcome=outcome, evidence='synthetic invariant test', clear=True,
    )


def _synthetic_clip(
    *,
    loss_frames: tuple[int, ...] = (18,),
    press_ms: int = 1575,
    forecast_frame: int = 10,
    forecast_contact_ms: int = 1600,
    with_studies: bool = False,
    with_inputs: bool = True,
    with_forecasts: bool = True,
) -> Clip:
    rng = np.random.default_rng(100)
    history = ResourceHistory(0.06)
    loss_set = sorted(set(loss_frames))
    samples = []
    for i in range(1, 34):
        img = rng.integers(0, 255, (112, 192, 3), dtype=np.uint8)
        jpeg = cv2.imencode('.jpg', img)[1].tobytes()
        level = round(0.9 - 0.2 * sum(1 for lf in loss_set if lf <= i), 3)
        loss = history.observe(i, 1000 + i * 30, level)
        samples.append(Sample(i, 1000 + i * 30, 3, jpeg, level, loss, Motion((0.0, 0.0, 1.0), ()), 1))

    trial = dict(
        frame=forecast_frame, policy=3, reason='timed_guard', move=83,
        control='q', companion='e', hold_ms=130, lead_ms=40,
        state='finished', presses={'q': 1, 'e': 1},
    )
    forecast = Forecast(
        83, forecast_frame, 1000 + forecast_frame * 30, forecast_contact_ms,
        0.7, 1.0, False, 'prior_clip:track:1:1', subject=41,
    )
    edges = tuple(
        Edge(ms, 3, key, down, 0, 0, forecast_frame if down else None, False, 'reflex:timed_guard')
        for ms, key, down in (
            (press_ms - 5, 'e', True), (press_ms, 'q', True),
            (press_ms + 130, 'q', False), (press_ms + 132, 'e', False),
        )
    )
    clip = Clip(
        tuple(samples),
        edges if with_inputs else (),
        (),
        (trial,) if with_inputs else (),
        forecasts=(forecast,) if with_forecasts else (),
    )
    if with_studies:
        studies = []
        resp = ResponseWindow.model_validate(_PLAN.model_dump(include=set(ResponseWindow.model_fields)))
        for loss in clip.discrete_losses:
            ev = ImpactEvidence(key=f'{loss.frame:032x}', response=resp, before=loss.before, after=loss.after, reaction_ms=18)
            view = View(subject=1, anchor=9, lead_ms=loss.at_ms - 1270, span_ms=120, poses='12' * 600, threshold=0.3, margin=0.05)
            prop = TimingProposal.model_validate(propose_timing(ev.model_dump(), [view.model_dump()]))
            studies.append(Study(frame=loss.frame, at_ms=loss.at_ms, tested=1, passes=1, candidates=[view], timing=prop))
        clip = replace(clip, studies=tuple(studies))
    return clip


def _run_pair(clip: Clip, notes: list[Strike], *, false_alarms: tuple[int, ...] = ()):
    moves = {83: _seed_move(83), 91: _seed_move(91, 'other:track:1:1')}
    motor = MotorMemory(moves=list(moves.values()), serial=91)
    rows = motor.advance(clip, notes, fingerprint(clip), false_alarms=false_alarms)
    return rows, moves


def test_link_timing_consumes_owned_loss_only_for_single_and_dual_studies():
    exact_91 = _strike(91, 10, 18)
    later_83 = _strike(83, 11, 20)

    # 1) Single loss + Study at f18: only move 91 owns f18; move 83 must NOT steal Study 18 (stays at baseline 60ms).
    clip_one = _synthetic_clip(loss_frames=(18,), with_studies=True, with_inputs=False, with_forecasts=False)
    clip_no_study = replace(clip_one, studies=())
    _, ctrl_moves = _run_pair(clip_no_study, [exact_91, later_83])
    baseline_83 = ctrl_moves[83].experiment(_PLAN)
    assert baseline_83 == 60

    for ordered in ([exact_91, later_83], [later_83, exact_91]):
        rows, moves = _run_pair(clip_one, ordered)
        by_c = {r['contact']: r for r in rows if 'contact' in r}
        assert by_c[18]['timing_link'] == 'first_trial' and by_c[18]['proposed_lead_ms'] == 70
        assert by_c[20]['timing_link'] == 'missing_or_ambiguous_impact'
        assert [int(e.key, 16) for e in moves[91].timing_experiments] == [18]
        assert moves[83].timing_experiments == []
        assert moves[91].experiment(_PLAN) == 70
        assert moves[83].experiment(_PLAN) == baseline_83

    # 2) Separate exact losses (18 & 20) + separate Studies (18 & 20): each move links its own Study cleanly!
    clip_two = _synthetic_clip(loss_frames=(18, 20), with_studies=True, with_inputs=False, with_forecasts=False)
    for ordered in ([exact_91, later_83], [later_83, exact_91]):
        rows, moves = _run_pair(clip_two, ordered)
        by_c = {r['contact']: r for r in rows if 'contact' in r}
        assert by_c[18]['timing_link'] == 'first_trial'
        assert by_c[20]['timing_link'] == 'first_trial'
        assert [int(e.key, 16) for e in moves[91].timing_experiments] == [18]
        assert [int(e.key, 16) for e in moves[83].timing_experiments] == [20]
        assert moves[91].experiment(_PLAN) == 70 and moves[83].experiment(_PLAN) == 70


def test_exact_non_hit_loss_conflict_contested_forecast_and_refuted_impact():
    clip = _synthetic_clip(loss_frames=(18,), press_ms=1575, forecast_contact_ms=1600)

    # 1) Non-hit (91@18 perfect) sits directly on loss 18: 83@20 hit must NOT adopt loss 18 as confirmed evidence.
    non_hit = _strike(91, 10, 18, outcome='perfect')
    neighbor_hit = _strike(83, 11, 20, outcome='hit')
    for ordered in ([non_hit, neighbor_hit], [neighbor_hit, non_hit]):
        rows, moves = _run_pair(clip, ordered)
        by_c = {r['contact']: r for r in rows if 'contact' in r}
        assert by_c[20]['status'] == 'ambiguous_shared_loss'
        assert by_c[20]['timing_result'] == 'conflicting_prior_loss'
        assert next(r for r in rows if r.get('status') == 'guard_audit')['finding'] == 'ambiguous_or_no_hit'
        assert moves[83].trials == [] and moves[83].exposures == [] and moves[83].residuals == [99, 51]

    # 2) Two equidistant contacts of same move (18 hit & 22 perfect vs 1600 forecast) ->
    #    forecast is explicitly contested; audit_guards must NOT bypass and write same_move exposure.
    eq_hit = _strike(83, 10, 18, outcome='hit')
    eq_parry = _strike(83, 10, 22, outcome='perfect')
    for ordered in ([eq_hit, eq_parry], [eq_parry, eq_hit]):
        frames = {s.frame: s for s in clip.samples}
        batch = attribute_strike_batch(clip, frames, ordered, known_moves={83: _seed_move(83)})
        assert 10 in batch.contested_forecasts and batch.forecast_owners == {}
        rows, moves = _run_pair(clip, ordered)
        assert next(r for r in rows if r.get('status') == 'guard_audit')['finding'] == 'ambiguous_or_no_hit'
        assert moves[83].trials == [] and moves[83].exposures == [] and moves[83].residuals == [99, 51]

    # 3) Refuted anonymous impact forecast must NOT still produce a perfect trial; unrefuted control still works.
    no_loss = replace(clip, samples=tuple(replace(s, level=0.9, loss=None) for s in clip.samples))
    imp_key = 'c' * 32
    anon = replace(
        no_loss,
        forecasts=(replace(no_loss.forecasts[0], move=None, impact_key=imp_key),),
        trials=(dict(no_loss.trials[0], move=None, impact_key=imp_key),),
    )
    parry_20 = _strike(83, 10, 20, outcome='perfect')
    rows_ref, moves_ref = _run_pair(anon, [parry_20], false_alarms=(10,))
    assert any(r.get('status') == 'refuted_impact' and r.get('frame') == 10 for r in rows_ref)
    assert moves_ref[83].trials == [] and moves_ref[83].experiment(_PLAN) == 60

    rows_ok, moves_ok = _run_pair(anon, [parry_20], false_alarms=())
    assert rows_ok[0]['timing_result'] == 'perfect'
    assert [(t.result, t.actual_ms) for t in moves_ok[83].trials] == [('perfect', 25)]
    assert moves_ok[83].experiment(_PLAN) == 35


def test_same_contact_unknown_opposite_and_equivalent_duplicates_are_order_independent():
    clip = _synthetic_clip(loss_frames=(18,), press_ms=1575, forecast_contact_ms=1600)
    unknown_18 = _strike(999, 10, 18, outcome='hit')
    valid_91 = _strike(91, 10, 18, outcome='hit')
    later_83 = _strike(83, 11, 20, outcome='hit')

    # 1) Unknown move 999 on f18 must be rejected first and NEVER knock out valid 91@18 in any order.
    for ordered in ([unknown_18, valid_91, later_83], [later_83, valid_91, unknown_18]):
        rows, moves = _run_pair(clip, ordered)
        assert any(r.get('contact') == 18 and r.get('status') == 'unknown_identity' for r in rows)
        assert any(r.get('contact') == 18 and r.get('move') == 91 for r in rows)
        row_20 = next(r for r in rows if r.get('contact') == 20)
        assert row_20['observed_ms'] == 1600 and row_20['error_ms'] == 0 and row_20['timing_result'] == 'hit'
        assert [(t.result, t.actual_ms) for t in moves[83].trials] == [('hit', 25)]
        assert moves[83].exposures == [] and moves[83].residuals == [99, 51, 0]

    # 2) Opposite valid labels on the same contact frame (perfect vs hit) -> BOTH quarantined regardless of order.
    no_loss = replace(clip, samples=tuple(replace(s, level=0.9, loss=None) for s in clip.samples))
    parry_20 = _strike(83, 11, 20, outcome='perfect')
    hit_20 = _strike(83, 11, 20, outcome='hit')
    for ordered in ([parry_20, hit_20], [hit_20, parry_20]):
        rows, moves = _run_pair(no_loss, ordered)
        strike_rows = [r for r in rows if r.get('contact') == 20]
        assert [r['status'] for r in strike_rows] == ['conflicting_duplicate_contact', 'conflicting_duplicate_contact']
        assert moves[83].trials == [] and moves[83].exposures == [] and moves[83].residuals == [99, 51]

    # 3) Equivalent duplicate on the same contact frame -> single credit, no duplication.
    rows_eq, moves_eq = _run_pair(no_loss, [parry_20, parry_20.model_copy()])
    statuses = [r['status'] for r in rows_eq if r.get('contact') == 20]
    assert sorted(statuses) == ['duplicate_contact', 'shadow']
    assert [(t.result, t.actual_ms) for t in moves_eq[83].trials] == [('perfect', 25)]
    assert moves_eq[83].residuals == [99, 51, 0]


def test_credited_moves_and_false_alarm_conflicts_are_invariant_to_notes_order():
    # 1) Two uniquely matched forecasts for move 83 (error +30 at f18, error 0 at f27):
    #    canonical chronological credit yields identical residuals=[99, 51, 30] in both orders.
    base_two = _synthetic_clip(loss_frames=(18, 27), with_inputs=False, with_forecasts=True)
    f1 = replace(base_two.forecasts[0], contact_ms=1510, validated=True)
    f2 = replace(f1, frame=20, ms=1600, contact_ms=1810)
    clip_two = replace(base_two, forecasts=(f1, f2))
    s1, s2 = _strike(83, 10, 18), _strike(83, 19, 27)
    for ordered in ([s1, s2], [s2, s1]):
        rows, moves = _run_pair(clip_two, ordered)
        by_c = {r['contact']: r for r in rows if 'contact' in r}
        assert by_c[18]['error_ms'] == 30 and by_c[27]['error_ms'] == 0
        assert moves[83].residuals == [99, 51, 30]

    # 2) One alarm (f10 -> 1450) + one clean forecast (f17 -> 1690) with strikes at f18 (1540) and f23 (1690):
    #    f23 strictly wins the clean forecast (error=0, residual=0) while f18 conflicts with f10 (+90) in both orders.
    base_mix = _synthetic_clip(loss_frames=(18, 23), with_inputs=False, with_forecasts=True)
    alarm = replace(base_mix.forecasts[0], contact_ms=1450, validated=True)
    clean = replace(alarm, frame=17, ms=1510, contact_ms=1690)
    clip_mix = replace(base_mix, forecasts=(alarm, clean))
    m1, m2 = _strike(83, 10, 18), _strike(83, 16, 23)
    for ordered in ([m1, m2], [m2, m1]):
        rows, moves = _run_pair(clip_mix, ordered, false_alarms=(10,))
        by_c = {r['contact']: r for r in rows if 'contact' in r}
        assert by_c[18]['status'] == 'conflicting_false_alarm' and by_c[18]['error_ms'] == 90
        assert by_c[23]['status'] == 'shadow' and by_c[23]['error_ms'] == 0
        assert moves[83].residuals == [99, 51, 0]
