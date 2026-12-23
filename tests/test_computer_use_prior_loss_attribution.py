"""Synthetic regressions for contradictory prior-loss attribution, calibration separation, and counter-examples."""
from __future__ import annotations

import cv2
import numpy as np
import pytest

from src.computer_use.fast_actor.learning.evidence_schema import resolve_strike_contact_ms
from src.computer_use.fast_actor.learning.motor_learning import MotorMemory, outcome
from src.computer_use.fast_actor.learning.strike_timing import resolve_strike_contact
from src.computer_use.fast_actor.learning.recording import Clip, Edge, Sample
from src.computer_use.fast_actor.learning.replay import fingerprint
from src.computer_use.realtime.move_clock import Forecast, Move, Prefix, Strike
from src.computer_use.realtime.phase_match import NamedView
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.trajectory import Motion


def _jpeg_frame(seed: int, *, active: bool = False) -> bytes:
    rng = np.random.default_rng(seed)
    img = rng.integers(0, 20, (112, 192, 3), dtype=np.uint8)
    if active:
        img[22:90, 48:144] = rng.integers(10, 250, (68, 96, 3), dtype=np.uint8)
    return cv2.imencode('.jpg', img)[1].tobytes()


def _make_clip(
    frame_specs: list[tuple[int, int, int]],
    *,
    forecasts: tuple[Forecast, ...] = (),
    losses: dict[int, Loss] | None = None,
    trials: tuple[dict, ...] = (),
    inputs: tuple[Edge, ...] = (),
    active_from: int = 2,
) -> Clip:
    loss_map = losses or {}
    samples = tuple(
        Sample(
            frame=fid,
            ms=ms,
            policy=52,
            jpeg=_jpeg_frame(300 + idx, active=(idx >= active_from)),
            level=loss_map[fid].after if fid in loss_map else 0.525,
            loss=loss_map.get(fid),
            motion=Motion((0.0, 0.0, 1.0), ()),
            segment=seg,
        )
        for idx, (fid, ms, seg) in enumerate(frame_specs)
    )
    return Clip(samples, inputs, (), trials, forecasts=forecasts)


def _seed_move(move_id: int = 83, *, view_source: str = 'prior_clip:track:936:9127', residuals=(99, 51)) -> Move:
    rng = np.random.default_rng(move_id)
    prefix = Prefix(
        source='prior_clip:motion:9127:9134',
        width=14,
        height=10,
        lead_ms=118,
        threshold=0.30,
        verified=False,
        features=rng.integers(0, 255, size=(10, 14, 4), dtype=np.uint8).tobytes().hex(),
    )
    view = NamedView(
        subject=936,
        anchor=9127,
        lead_ms=118,
        span_ms=120,
        poses=rng.integers(10, 245, size=600, dtype=np.uint8).tobytes().hex(),
        threshold=0.28,
        margin=0.15,
        source=view_source,
        verified=False,
    )
    return Move(
        number=move_id,
        name='close_horizontal_sweep',
        prefixes=[prefix],
        views=[view],
        residuals=list(residuals),
        recent_outcomes=[True, True, False, False, False],
        rejected=3,
    )


def _strike(move: int | None, windup: int, contact: int, *, outcome_label: str = 'hit') -> Strike:
    return Strike(
        move=move,
        name='close_horizontal_sweep',
        windup=windup,
        box=dict(left=250, top=200, right=750, bottom=800),
        contact=contact,
        outcome=outcome_label,
        evidence='synthetic strike test evidence',
        clear=True,
    )


def _r168_synthetic_fixture(*, contact_frame: int = 6348, outcome_label: str = 'hit', press_shift_ms: int = 110060, press_d_ms: int = 110071):
    """Purely synthetic replica of the r168 f6338/f6340/f6342/f6348 timeline."""
    specs = [
        (6326, 109758, 8), (6328, 109791, 8), (6330, 109825, 8), (6332, 109858, 8),
        (6334, 109891, 8), (6336, 109925, 8), (6338, 109958, 8), (6340, 109990, 8),
        (6342, 110023, 8), (6344, 110058, 8), (6346, 110091, 8), (6348, 110125, 8),
        (6350, 110158, 8), (6352, 110191, 8), (6354, 110225, 8), (6356, 110258, 8),
        (6358, 110291, 8), (6360, 110325, 8),
    ]
    view_src = 'prior_clip:track:936:9127'
    forecast = Forecast(83, 6338, 109958, 110118, 0.2979, 1.0, False, view_src, correction_ms=75, subject=893)
    loss = Loss(frame=6340, at_ms=109990, confirmed_ms=110023, before=0.525, after=0.3875)
    trial = dict(
        frame=6338, policy=52, reason='timed_guard', move=83,
        control='d', companion='shift', hold_ms=190, lead_ms=78,
        state='finished', presses={'d': 1, 'shift': 1},
    )
    edges = (
        Edge(109900, 52, 'w', True, 0, 0, None, False, 'keys'),
        Edge(110050, 52, 'w', False, 0, 0, None, False, 'keys'),
        Edge(press_shift_ms, 52, 'shift', True, 0, 0, 6338, False, 'reflex:timed_guard'),
        Edge(press_d_ms, 52, 'd', True, 0, 0, 6338, False, 'reflex:timed_guard'),
        Edge(110247, 52, 'd', False, 0, 0, None, False, 'reflex:timed_guard'),
    )
    clip = _make_clip(specs, forecasts=(forecast,), losses={6342: loss}, trials=(trial,), inputs=edges)
    move = _seed_move(83, view_source=view_src)
    strike = _strike(83, 6338, contact_frame, outcome_label=outcome_label)
    return clip, forecast, move, strike


def test_post_loss_combo_is_not_written_as_early_trial_or_calibration():
    clip, forecast, move, strike = _r168_synthetic_fixture()
    frames = {s.frame: s for s in clip.samples}

    # 1) Contact resolution preserves the visual observation while flagging the prior loss contradiction.
    res = resolve_strike_contact(clip, frames, strike, frames[6338], frames[6348])
    assert res.uncertain is True
    assert res.basis == 'ambiguous_prior_loss'
    assert res.contact_ms == 110125 and res.visual_ms == 110125
    assert res.prior_loss_frame == 6340 and res.prior_loss_ms == 109990 and res.prior_loss_confirmed_ms == 110023
    assert resolve_strike_contact_ms(clip, frames, strike, frames[6338], frames[6348]) == 110125

    # 2) Direct outcome() guard rejects the post-loss chord independently of MotorMemory.advance().
    direct_move = move.model_copy(deep=True)
    assert outcome(clip, forecast, strike, 110125, frames[6338], direct_move) == 'conflicting_prior_loss'
    assert direct_move.trials == []

    # 3) MotorMemory.advance() records uncertainty cleanly and leaves Move memory completely unpolluted.
    before_move = move.model_dump()
    motor = MotorMemory(moves=[move], serial=83)
    rows = motor.advance(clip, [strike], fingerprint(clip))

    strike_row = rows[0]
    assert strike_row['status'] == 'ambiguous_prior_loss'
    assert strike_row['contact_basis'] == 'ambiguous_prior_loss'
    assert strike_row['visual_contact_ms'] == 110125
    assert strike_row['prior_loss_frame'] == 6340
    assert strike_row['prior_loss_ms'] == 109990
    assert strike_row['prior_loss_confirmed_ms'] == 110023
    assert strike_row['forecast_frame'] == 6338
    assert strike_row['predicted_ms'] == 110118
    assert strike_row['error_ms'] == 7
    assert strike_row['calibration_skipped'] == 'ambiguous_prior_loss'
    assert strike_row['trial_press_ms'] == 110071
    assert strike_row['press_after_prior_loss_ms'] == 81
    assert strike_row['timing_result'] == 'conflicting_prior_loss'

    audit_row = next(r for r in rows if r.get('status') == 'guard_audit')
    assert audit_row['finding'] == 'ambiguous_or_no_hit'
    assert move.model_dump() == before_move


def test_closer_visual_contact_within_120ms_and_pre_loss_press_and_new_move_all_stay_quarantined():
    # A) Contact f6346=110091 is within 120ms of loss f6340=109990, yet loss-windup=32ms < 80ms -> still ambiguous.
    clip_close, _, move_close, strike_close = _r168_synthetic_fixture(contact_frame=6346)
    before_close = move_close.model_dump()
    rows_close = MotorMemory(moves=[move_close], serial=83).advance(clip_close, [strike_close], fingerprint(clip_close))
    assert rows_close[0]['status'] == 'ambiguous_prior_loss'
    assert rows_close[0]['timing_result'] == 'conflicting_prior_loss'
    assert move_close.model_dump() == before_close

    # B) Even if the chord pressed BEFORE the prior loss (109975 < 109990), late visual contact 110125
    #    would fabricate actual_ms=150 instead of ~15ms -> must quarantine without writing a distorted trial.
    clip_pre, _, move_pre, strike_pre = _r168_synthetic_fixture(press_shift_ms=109968, press_d_ms=109975)
    before_pre = move_pre.model_dump()
    rows_pre = MotorMemory(moves=[move_pre], serial=83).advance(clip_pre, [strike_pre], fingerprint(clip_pre))
    assert rows_pre[0]['status'] == 'ambiguous_prior_loss'
    assert rows_pre[0]['timing_result'] == 'ambiguous_prior_loss'
    assert move_pre.model_dump() == before_pre

    # C) Unidentified new move (move=None) with contradictory prior loss must NOT mint a poisoned Move template.
    clip_new, _, _, _ = _r168_synthetic_fixture()
    motor_new = MotorMemory()
    rows_new = motor_new.advance(clip_new, [_strike(None, 6338, 6348)], fingerprint(clip_new))
    assert rows_new[0]['status'] == 'ambiguous_prior_loss'
    assert motor_new.moves == []


def test_prior_loss_between_earlier_forecast_and_windup_and_mislabeled_evade_and_multiple_losses():
    # 1) Forecast fired at f6334 (109891), loss occurred at f6336 (109925) BEFORE windup f6338 (109958),
    #    chord pressed after loss (110071), contact f6348 (110125) uncorroborated -> must block calibration & trial.
    clip_base, _, move_early, strike_early = _r168_synthetic_fixture()
    f_early = Forecast(83, 6334, 109891, 110118, 0.30, 1.0, False, 'prior_clip:track:936:9127', correction_ms=75, subject=893)
    early_loss = Loss(frame=6336, at_ms=109925, confirmed_ms=109958, before=0.525, after=0.3875)
    samples = tuple(
        Sample(**{**s.__dict__, 'loss': early_loss if s.frame == 6338 else None})
        for s in clip_base.samples
    )
    trial_early = dict(
        frame=6334, policy=52, reason='timed_guard', move=83,
        control='d', companion='shift', hold_ms=190, lead_ms=78,
        state='finished', presses={'d': 1, 'shift': 1},
    )
    edges_early = (
        Edge(110060, 52, 'shift', True, 0, 0, 6334, False, 'reflex:timed_guard'),
        Edge(110071, 52, 'd', True, 0, 0, 6334, False, 'reflex:timed_guard'),
    )
    clip_early = Clip(samples, edges_early, (), (trial_early,), forecasts=(f_early,))
    before_early = move_early.model_dump()
    rows_early = MotorMemory(moves=[move_early], serial=83).advance(clip_early, [strike_early], fingerprint(clip_early))
    assert rows_early[0]['status'] == 'ambiguous_prior_loss'
    assert rows_early[0]['timing_result'] == 'conflicting_prior_loss'
    assert move_early.model_dump() == before_early

    # 2) Even if a late visual contact was mislabeled 'evade' after an unexplained post-forecast loss,
    #    outcome() still blocks writing an early-defense trial.
    clip_evade, f_evade, move_evade, strike_evade = _r168_synthetic_fixture(outcome_label='evade')
    frames_ev = {s.frame: s for s in clip_evade.samples}
    assert outcome(clip_evade, f_evade, strike_evade, 110125, frames_ev[6338], move_evade) == 'conflicting_prior_loss'
    assert move_evade.trials == []

    # 3) Multiple unclaimed losses within ±120ms of visual contact (none exact) -> ambiguous_multiple_losses.
    specs = [(i, 1000 + i * 30, 1) for i in range(1, 25)]
    loss_a = Loss(frame=15, at_ms=1450, confirmed_ms=1480, before=0.8, after=0.6)
    loss_b = Loss(frame=19, at_ms=1570, confirmed_ms=1600, before=0.6, after=0.4)
    f_multi = Forecast(83, 10, 1300, 1510, 0.5, 1.0, False, 'prior_clip:track:936:9127', subject=1)
    clip_amb = _make_clip(specs, forecasts=(f_multi,), losses={16: loss_a, 20: loss_b})
    move_amb = _seed_move(83)
    before_amb = move_amb.model_dump()
    rows_amb = MotorMemory(moves=[move_amb], serial=83).advance(clip_amb, [_strike(83, 10, 17)], fingerprint(clip_amb))
    assert rows_amb[0]['status'] == 'ambiguous_multiple_losses'
    assert rows_amb[0]['loss_frames'] == [15, 19]
    assert move_amb.model_dump() == before_amb


def test_counterexamples_normal_defense_aligned_hit_late_press_multihit_segments_and_decline():
    # 1) Normal defense (guard/perfect/evade) after an earlier unrelated loss before windup/forecast -> preserved!
    specs_norm = [(i, 1000 + i * 40, 8) for i in range(1, 30)]
    old_loss = Loss(frame=4, at_ms=1160, confirmed_ms=1200, before=0.9, after=0.7)
    f_norm = Forecast(83, 14, 1560, 1800, 0.65, 1.0, False, 'prior_clip:track:936:9127', correction_ms=10, subject=1)
    trial_norm = dict(frame=14, policy=52, reason='timed_guard', move=83, control='d', companion='shift',
                      hold_ms=190, lead_ms=100, state='finished', presses={'d': 1, 'shift': 1})
    edges_norm = (
        Edge(1690, 52, 'shift', True, 0, 0, 14, False, 'reflex:timed_guard'),
        Edge(1700, 52, 'd', True, 0, 0, 14, False, 'reflex:timed_guard'),
    )
    clip_norm = _make_clip(specs_norm, forecasts=(f_norm,), losses={5: old_loss}, trials=(trial_norm,), inputs=edges_norm)
    move_norm = _seed_move(83)
    rows_norm = MotorMemory(moves=[move_norm], serial=83).advance(
        clip_norm, [_strike(83, 14, 20, outcome_label='perfect')], fingerprint(clip_norm),
    )
    assert rows_norm[0]['timing_result'] == 'perfect'
    assert move_norm.trials[-1].actual_ms == 100 and move_norm.trials[-1].result == 'perfect'
    assert move_norm.residuals[-1] == 10 and move_norm.views[0].verified is True

    # 2) Clean failed defense (press before confirmed loss aligned with contact) -> calibrated AND trial written.
    loss_hit = Loss(frame=20, at_ms=1800, confirmed_ms=1840, before=0.7, after=0.5)
    clip_hit = _make_clip(specs_norm, forecasts=(f_norm,), losses={21: loss_hit}, trials=(trial_norm,), inputs=edges_norm)
    move_hit = _seed_move(83)
    rows_hit = MotorMemory(moves=[move_hit], serial=83).advance(
        clip_hit, [_strike(83, 14, 21, outcome_label='hit')], fingerprint(clip_hit),
    )
    assert rows_hit[0]['observed_ms'] == 1800 and rows_hit[0]['timing_result'] == 'hit'
    assert move_hit.trials[-1].actual_ms == 100 and move_hit.trials[-1].result == 'hit'

    # 3) Clean late press against an aligned hit loss -> prediction calibrates cleanly, trial rejected as late_or_confounded.
    late_edges = (
        Edge(1810, 52, 'shift', True, 0, 0, 14, False, 'reflex:timed_guard'),
        Edge(1820, 52, 'd', True, 0, 0, 14, False, 'reflex:timed_guard'),
    )
    clip_late = _make_clip(specs_norm, forecasts=(f_norm,), losses={21: loss_hit}, trials=(trial_norm,), inputs=late_edges)
    move_late = _seed_move(83)
    rows_late = MotorMemory(moves=[move_late], serial=83).advance(
        clip_late, [_strike(83, 14, 21, outcome_label='hit')], fingerprint(clip_late),
    )
    assert rows_late[0]['observed_ms'] == 1800 and rows_late[0]['timing_result'] == 'late_or_confounded'
    assert move_late.trials == []
    assert move_late.residuals[-1] == 10 and move_late.views[0].verified is True

    # 4) Multi-hit combo (Hit 1 drops HP at 1400, Hit 2 is cleanly parried at 1800 AND another Hit 2 takes damage at 1800).
    loss_h1 = Loss(frame=10, at_ms=1400, confirmed_ms=1440, before=0.9, after=0.7)
    loss_h2 = Loss(frame=20, at_ms=1800, confirmed_ms=1840, before=0.7, after=0.5)
    f_h2 = Forecast(83, 8, 1320, 1800, 0.7, 1.0, False, 'prior_clip:track:936:9127', correction_ms=0, subject=1)
    trial_h2 = dict(frame=8, policy=52, reason='timed_guard', move=83, control='d', companion='shift',
                    hold_ms=190, lead_ms=100, state='finished', presses={'d': 1, 'shift': 1})
    edges_h2 = (
        Edge(1690, 52, 'shift', True, 0, 0, 8, False, 'reflex:timed_guard'),
        Edge(1700, 52, 'd', True, 0, 0, 8, False, 'reflex:timed_guard'),
    )
    # 4a) Hit 1 labeled + Hit 2 parried (even though Hit 2 windup/forecast preceded Hit 1).
    clip_combo_parry = _make_clip(specs_norm, forecasts=(f_h2,), losses={11: loss_h1}, trials=(trial_h2,), inputs=edges_h2)
    move_cp = _seed_move(83)
    rows_cp = MotorMemory(moves=[move_cp], serial=83).advance(
        clip_combo_parry,
        [_strike(None, 5, 10, outcome_label='hit'), _strike(83, 8, 20, outcome_label='perfect')],
        fingerprint(clip_combo_parry),
    )
    assert rows_cp[1]['timing_result'] == 'perfect'
    assert move_cp.trials[-1].actual_ms == 100 and move_cp.trials[-1].result == 'perfect'

    # 4b) Hit 1 unlabeled + Hit 2 corroborated by its own loss_h2 after press -> Hit 2 still accepted cleanly!
    clip_combo_hit2 = _make_clip(specs_norm, forecasts=(f_h2,), losses={11: loss_h1, 21: loss_h2}, trials=(trial_h2,), inputs=edges_h2)
    move_ch = _seed_move(83)
    rows_ch = MotorMemory(moves=[move_ch], serial=83).advance(
        clip_combo_hit2, [_strike(83, 8, 20, outcome_label='hit')], fingerprint(clip_combo_hit2),
    )
    assert rows_ch[0]['observed_ms'] == 1800 and rows_ch[0]['timing_result'] == 'hit'
    assert move_ch.trials[-1].actual_ms == 100 and move_ch.trials[-1].result == 'hit'

    # 5) Different segment: even within <=100ms across a segment cut, a segment-7 loss must NOT contaminate segment 8.
    specs_seg = [
        (5, 1175, 7), (6, 1210, 7), (7, 1245, 7), (8, 1275, 7),
        (9, 1280, 8), (10, 1285, 8), (11, 1300, 8), (12, 1320, 8),
        (13, 1340, 8), (14, 1375, 8), (15, 1410, 8), (16, 1445, 8),
        (17, 1480, 8), (18, 1515, 8), (19, 1550, 8), (20, 1585, 8),
    ]
    seg7_loss = Loss(frame=7, at_ms=1245, confirmed_ms=1275, before=0.8, after=0.6)
    f_seg8 = Forecast(83, 9, 1280, 1340, 0.7, 1.0, False, 'prior_clip:track:936:9127', correction_ms=0, subject=1)
    trial_seg8 = dict(frame=9, policy=52, reason='timed_guard', move=83, control='d', companion=None,
                      hold_ms=160, lead_ms=40, state='finished', presses={'d': 1})
    clip_seg = _make_clip(
        specs_seg, forecasts=(f_seg8,), losses={8: seg7_loss}, trials=(trial_seg8,),
        inputs=(Edge(1300, 52, 'd', True, 0, 0, 9, False, 'reflex:timed_guard'),),
    )
    move_seg = _seed_move(83)
    rows_seg = MotorMemory(moves=[move_seg], serial=83).advance(
        clip_seg, [_strike(83, 9, 13, outcome_label='guard')], fingerprint(clip_seg),
    )
    # 1340 - 1245 = 95ms <= 100ms, yet segment 7 != segment 8 -> normal guard accepted!
    assert rows_seg[0]['timing_result'] == 'guard'
    assert move_seg.trials[-1].actual_ms == 40 and move_seg.trials[-1].result == 'guard'

    # 6) Cumulative sustained decline (decline_from is not None) is NOT a discrete impact and must NOT block.
    clip_r168, _, move_dec, strike_dec = _r168_synthetic_fixture()
    decline_loss = Loss(frame=6340, at_ms=109990, confirmed_ms=110023, before=0.525, after=0.3875, decline_from=6326)
    samples_dec = tuple(
        Sample(**{**s.__dict__, 'loss': decline_loss if s.frame == 6342 else None})
        for s in clip_r168.samples
    )
    clip_dec = Clip(samples_dec, clip_r168.inputs, (), clip_r168.trials, forecasts=clip_r168.forecasts)
    rows_dec = MotorMemory(moves=[move_dec], serial=83).advance(clip_dec, [strike_dec], fingerprint(clip_dec))
    assert rows_dec[0]['timing_result'] == 'hit'
    assert move_dec.trials[-1].result == 'hit'
