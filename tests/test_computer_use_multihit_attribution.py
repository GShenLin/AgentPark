"""Synthetic regressions for order-independent multi-hit loss/forecast attribution and guard_audit alignment."""
from __future__ import annotations

import cv2
import numpy as np

from src.computer_use.fast_actor.learning.motor_learning import MotorMemory
from src.computer_use.fast_actor.learning.recording import Clip, Edge, Sample
from src.computer_use.fast_actor.learning.replay import fingerprint
from src.computer_use.realtime.move_clock import Forecast, Move, Strike
from src.computer_use.realtime.phase_match import NamedView
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.trajectory import Motion


def _seed_move(move_id: int = 83, *, source: str = 'prior_clip:track:1:1') -> Move:
    view = NamedView(
        subject=1,
        anchor=1,
        lead_ms=118,
        span_ms=120,
        poses='15' * 600,
        threshold=0.28,
        margin=0.15,
        source=source,
        verified=False,
    )
    return Move(
        number=move_id,
        name='combo_sweep',
        prefixes=[],
        views=[view],
        residuals=[99, 51],
        recent_outcomes=[True, True, False, False, False],
        rejected=3,
    )


def _strike(move: int | None, windup: int, contact: int, *, outcome: str = 'hit', name: str = 'combo_sweep') -> Strike:
    return Strike(
        move=move,
        name=name,
        windup=windup,
        contact=contact,
        box=dict(left=250, top=100, right=780, bottom=890),
        outcome=outcome,
        evidence='synthetic multi-hit test',
        clear=True,
    )


def _combo_clip(
    *,
    loss_frames: tuple[int, ...] = (18,),
    press_ms: int = 1575,
    forecast_frame: int = 10,
    forecast_contact_ms: int = 1600,
    cut_at: int | None = None,
    extra_forecasts: tuple[Forecast, ...] = (),
) -> Clip:
    rng = np.random.default_rng(100)
    samples = []
    loss_set = set(loss_frames)
    sorted_losses = sorted(loss_set)
    for i in range(1, 34):
        img = rng.integers(0, 255, (112, 192, 3), dtype=np.uint8)
        jpeg = cv2.imencode('.jpg', img)[1].tobytes()
        prior_count = sum(1 for lf in sorted_losses if lf < i - 1)
        prev_lvl = round(0.9 - 0.2 * prior_count, 3)
        loss = (
            Loss(i - 1, 1000 + 30 * (i - 1), 1000 + 30 * i, prev_lvl, round(prev_lvl - 0.2, 3))
            if (i - 1) in loss_set
            else None
        )
        level = round(0.9 - 0.2 * sum(1 for lf in sorted_losses if lf <= i), 3)
        seg = 1 if cut_at is None or i < cut_at else 2
        samples.append(Sample(i, 1000 + i * 30, 3, jpeg, level, loss, Motion((0.0, 0.0, 1.0), ()), seg))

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
            (press_ms - 5, 'e', True),
            (press_ms, 'q', True),
            (press_ms + 130, 'q', False),
            (press_ms + 132, 'e', False),
        )
    )
    return Clip(tuple(samples), edges, (), (trial,), forecasts=(forecast, *extra_forecasts))


def _run(clip: Clip, notes: list[Strike], *, false_alarms: tuple[int, ...] = ()):
    move = _seed_move(83)
    before = move.model_dump()
    motor = MotorMemory(moves=[move], serial=83)
    rows = motor.advance(clip, notes, fingerprint(clip), false_alarms=false_alarms)
    return rows, move, before


def test_contested_non_exact_shared_loss_is_order_independent_and_blocks_writes():
    clip = _combo_clip(loss_frames=(18,), press_ms=1575, forecast_contact_ms=1600)
    first = _strike(None, 6, 16, outcome='hit')   # 1480ms (60ms before loss 1540)
    second = _strike(83, 10, 20, outcome='hit')   # 1600ms (60ms after loss 1540)

    for ordered in ([first, second], [second, first]):
        rows, move, before = _run(clip, ordered)
        by_contact = {r['contact']: r for r in rows if 'contact' in r}
        assert by_contact[16]['status'] == 'ambiguous_shared_loss'
        assert by_contact[20]['status'] == 'ambiguous_shared_loss'
        assert by_contact[20]['prior_loss_frame'] == 18
        assert by_contact[20]['prior_loss_ms'] == 1540
        assert by_contact[20]['timing_result'] == 'conflicting_prior_loss'
        assert by_contact[20]['calibration_skipped'] == 'ambiguous_shared_loss'
        audit = next(r for r in rows if r.get('status') == 'guard_audit')
        assert audit['finding'] == 'ambiguous_or_no_hit'
        assert move.model_dump() == before


def test_exact_first_hit_claims_loss_and_preserves_second_hit_or_tight_parry_regardless_of_order():
    clip = _combo_clip(loss_frames=(18,), press_ms=1575, forecast_contact_ms=1600)
    exact_first = _strike(None, 6, 18, outcome='hit')    # exact match to loss 18 (1540ms)
    second_hit = _strike(83, 10, 20, outcome='hit')      # 1600ms
    second_parry = _strike(83, 10, 20, outcome='perfect')  # 1600ms (60ms after Hit 1's exact loss)

    # 1) Exact hit on first + hit on second -> order-independent hit trial + residual=0, no false exposure.
    for ordered in ([exact_first, second_hit], [second_hit, exact_first]):
        rows, move, _ = _run(clip, ordered)
        by_contact = {r['contact']: r for r in rows if 'contact' in r}
        assert by_contact[20]['observed_ms'] == 1600
        assert by_contact[20]['error_ms'] == 0
        assert by_contact[20]['timing_result'] == 'hit'
        assert len(move.trials) == 1 and move.trials[0].actual_ms == 25 and move.trials[0].result == 'hit'
        assert move.residuals == [99, 51, 0]
        assert move.exposures == []
        assert next(r for r in rows if r.get('status') == 'guard_audit')['finding'] == 'ambiguous_or_no_hit'

    # 2) Exact hit on first (1540) + tight perfect parry on second (1600, within 100ms) ->
    #    must NOT trigger conflicting_feedback and must NOT blame Hit 1's drop onto Move 83's exposure!
    for ordered in ([exact_first, second_parry], [second_parry, exact_first]):
        rows, move, _ = _run(clip, ordered)
        by_contact = {r['contact']: r for r in rows if 'contact' in r}
        assert by_contact[20]['timing_result'] == 'perfect'
        assert len(move.trials) == 1 and move.trials[0].actual_ms == 25 and move.trials[0].result == 'perfect'
        assert move.residuals == [99, 51, 0]
        assert move.exposures == []
        assert next(r for r in rows if r.get('status') == 'guard_audit')['finding'] == 'ambiguous_or_no_hit'

    # 3) Counter-check: non-exact first hit (1510) + loss (1570) + perfect (1600) CANNOT rule out conflict ->
    #    ±100ms conflicting_feedback remains enforced (never globally loosened).
    clip_non_exact = _combo_clip(loss_frames=(19,), press_ms=1575, forecast_contact_ms=1600)
    non_exact_first = _strike(None, 6, 17, outcome='hit')  # 1510ms (60ms before loss 1570)
    rows_ne, move_ne, _ = _run(clip_non_exact, [non_exact_first, second_parry])
    by_c_ne = {r['contact']: r for r in rows_ne if 'contact' in r}
    assert by_c_ne[20]['timing_result'] == 'conflicting_feedback'
    assert move_ne.trials == []
    assert move_ne.exposures == []


def test_same_move_two_clear_hits_and_equidistant_tie_are_order_independent():
    # 1) Same move (83), two exact losses (1540 & 1600), single forecast at 1600 -> second hit strictly wins forecast!
    clip = _combo_clip(loss_frames=(18, 20), press_ms=1575, forecast_contact_ms=1600)
    hit1 = _strike(83, 6, 18, outcome='hit')
    hit2 = _strike(83, 10, 20, outcome='hit')

    for ordered in ([hit1, hit2], [hit2, hit1]):
        rows, move, _ = _run(clip, ordered)
        by_contact = {r['contact']: r for r in rows if 'contact' in r}
        assert 'error_ms' not in by_contact[18]
        assert by_contact[20]['error_ms'] == 0
        assert by_contact[20]['observed_ms'] == 1600
        assert by_contact[20]['timing_result'] == 'hit'
        assert len(move.trials) == 1 and move.trials[0].actual_ms == 25 and move.trials[0].result == 'hit'
        assert move.residuals == [99, 51, 0]
        audit = next(r for r in rows if r.get('status') == 'guard_audit')
        assert audit['finding'] == 'same_move' and audit['drop_ms'] == 1600 and audit['lead_before_drop_ms'] == 25
        assert len(move.exposures) == 1 and move.exposures[0].actual_ms == 25 and move.exposures[0].same_move is True

    # 2) Symmetric equidistant tie (contacts 18=1540 & 22=1660, same windup=10, forecast=1600) ->
    #    neither steals forecast arbitrarily in either order.
    clip_tie = _combo_clip(loss_frames=(18, 22), press_ms=1575, forecast_frame=10, forecast_contact_ms=1600)
    tie_a = _strike(83, 10, 18, outcome='hit')
    tie_b = _strike(83, 10, 22, outcome='hit')
    for ordered in ([tie_a, tie_b], [tie_b, tie_a]):
        rows, move, _ = _run(clip_tie, ordered)
        by_contact = {r['contact']: r for r in rows if 'contact' in r}
        assert 'error_ms' not in by_contact[18] and 'error_ms' not in by_contact[22]
        assert move.trials == [] and move.residuals == [99, 51]


def test_invalid_or_conflicted_strike_cannot_claim_loss_to_whitewash_second_strike():
    clip = _combo_clip(loss_frames=(18,), press_ms=1575, forecast_contact_ms=1600)
    # 1) Unknown move ID (999) sits on exact loss 18 -> must be rejected and NOT claim loss 18.
    bogus_unknown = _strike(999, 6, 18, outcome='hit')
    real_second = _strike(83, 10, 20, outcome='hit')
    rows_u, move_u, _ = _run(clip, [bogus_unknown, real_second])
    by_c_u = {r['contact']: r for r in rows_u if 'contact' in r}
    assert by_c_u[18]['status'] == 'unknown_identity'
    assert by_c_u[20]['observed_ms'] == 1540
    assert by_c_u[20]['timing_result'] == 'late_or_confounded'
    assert move_u.trials == []

    # 2) False-alarm-conflicted strike (move 91 refuted at f14 while citing exact loss f18) ->
    #    disputed exact loss stays auditable and NEITHER move 91 nor neighbor move 83 inherits it.
    f_91 = Forecast(91, 14, 1420, 1540, 0.5, 1.0, False, 'other:track:2:2', subject=2)
    clip_c = _combo_clip(loss_frames=(18,), press_ms=1575, forecast_contact_ms=1600, extra_forecasts=(f_91,))
    move_83 = _seed_move(83)
    move_91 = _seed_move(91, source='other:track:2:2')
    motor = MotorMemory(moves=[move_83, move_91], serial=91)
    rows_c = motor.advance(
        clip_c,
        [_strike(91, 6, 18, outcome='hit'), real_second],
        fingerprint(clip_c),
        false_alarms=[14],
    )
    by_c_c = {r['contact']: r for r in rows_c if 'contact' in r}
    assert by_c_c[18]['status'] == 'conflicting_false_alarm'
    assert by_c_c[20]['status'] == 'ambiguous_shared_loss'
    assert by_c_c[20]['prior_loss_frame'] == 18 and by_c_c[20]['prior_loss_ms'] == 1540
    assert by_c_c[20]['timing_result'] == 'conflicting_prior_loss'
    assert by_c_c[20]['calibration_skipped'] == 'ambiguous_shared_loss'
    assert next(r for r in rows_c if r.get('status') == 'guard_audit')['finding'] == 'ambiguous_or_no_hit'
    assert move_83.trials == [] and move_83.exposures == [] and move_83.residuals == [99, 51]
    assert move_83.timing_experiments == [] and move_91.timing_experiments == [] and move_91.rejected == 3


def test_audit_guards_blocks_cross_segment_multiple_losses_and_r168_33ms_variant():
    # 1) Cut between strike contact (frame 20, seg 1, 1600ms) and loss (frame 21, seg 2, 1630ms):
    #    audit_guards must NEVER join the next-segment loss into a same_move exposure.
    clip_cut = _combo_clip(loss_frames=(21,), press_ms=1575, forecast_contact_ms=1600, cut_at=21)
    rows_cut, move_cut, _ = _run(clip_cut, [_strike(83, 10, 20, outcome='hit')])
    assert rows_cut[0]['timing_result'] == 'hit'
    assert next(r for r in rows_cut if r.get('status') == 'guard_audit')['finding'] == 'ambiguous_or_no_hit'
    assert move_cut.exposures == []

    # 2) Multiple unclaimed losses around contact=20 (1510ms & 1630ms):
    #    both main path AND audit_guards must quarantine with ZERO exposures.
    clip_multi = _combo_clip(loss_frames=(17, 21), press_ms=1575, forecast_contact_ms=1600)
    rows_m, move_m, before_m = _run(clip_multi, [_strike(83, 10, 20, outcome='hit')])
    assert rows_m[0]['status'] == 'ambiguous_multiple_losses'
    assert rows_m[0]['timing_result'] == 'conflicting_prior_loss'
    assert next(r for r in rows_m if r.get('status') == 'guard_audit')['finding'] == 'ambiguous_or_no_hit'
    assert move_m.model_dump() == before_m

    # 3) Short windup->loss (30ms < 80ms) with visual contact 30ms after loss (like r168 f6342 variant):
    #    both main path AND audit_guards must quarantine with ZERO exposures.
    clip_var = _combo_clip(loss_frames=(11,), press_ms=1380, forecast_frame=10, forecast_contact_ms=1450)
    rows_v, move_v, before_v = _run(clip_var, [_strike(83, 10, 12, outcome='hit')])
    assert rows_v[0]['status'] == 'ambiguous_prior_loss'
    assert rows_v[0]['timing_result'] == 'conflicting_prior_loss'
    assert next(r for r in rows_v if r.get('status') == 'guard_audit')['finding'] == 'ambiguous_or_no_hit'
    assert move_v.model_dump() == before_v
