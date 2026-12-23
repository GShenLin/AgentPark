"""Tests for contradictory strike vs false_alarms detection across review, incident analysis, and MotorMemory."""
from __future__ import annotations

from dataclasses import replace
import json
from threading import Event

import cv2
import numpy as np
import pytest

from src.computer_use.fast_actor.learning.evidence_schema import strike_false_alarm_conflicts
from src.computer_use.fast_actor.learning.incident_review import analyze
from src.computer_use.fast_actor.learning.motor_learning import MotorMemory
from src.computer_use.fast_actor.learning.recording import Clip, Edge, Sample
from src.computer_use.fast_actor.learning.replay import fingerprint
from src.computer_use.fast_actor.learning.review import review_episode
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.realtime.move_clock import Forecast, Move, Prefix, Strike
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.subject_tracks import Subject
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
    subjects_by_frame: dict[int, tuple[Subject, ...]] | None = None,
    trials: tuple[dict, ...] = (),
    inputs: tuple[Edge, ...] = (),
) -> Clip:
    loss_map = losses or {}
    subj_map = subjects_by_frame or {}
    samples = tuple(
        Sample(
            frame=fid,
            ms=ms,
            segment=seg,
            jpeg=_jpeg_frame(100 + idx, active=(idx >= 2)),
            level=loss_map[fid].after if fid in loss_map else 1.0,
            loss=loss_map.get(fid),
            motion=Motion((0.0, 0.0, 1.0), ()),
            policy=1,
            subjects=subj_map.get(fid, ()),
        )
        for idx, (fid, ms, seg) in enumerate(frame_specs)
    )
    return Clip(samples, inputs, (), trials, forecasts=forecasts)


def _seed_move(move_id: int, source: str, name: str = 'sweep') -> Move:
    data = np.random.default_rng(move_id).integers(0, 255, size=(10, 14, 4), dtype=np.uint8)
    prefix = Prefix(source=source, width=14, height=10, lead_ms=240, threshold=0.3, features=data.tobytes().hex())
    return Move(number=move_id, name=name, prefixes=[prefix])


def _strike_dict(move: int | None, windup: int, contact: int, *, clear: bool = True, outcome: str = 'hit', box=None) -> dict:
    return dict(
        move=move,
        name='observed_attack',
        windup=windup,
        box=box or dict(left=250, top=200, right=750, bottom=800),
        contact=contact,
        outcome=outcome,
        evidence='clear windup and impact on displayed frames',
        clear=clear,
    )


def _assessment_json(evidence_frame: int, *, strikes: list[dict], false_alarms: list[int]) -> str:
    return json.dumps(dict(
        outcome='defeat',
        evidence_frame=evidence_frame,
        terminal_evidence=dict(
            state='visible_defeat',
            source='displayed_frame',
            frame=evidence_frame,
            visible_fact='visible defeat state on frame',
        ),
        evidence='attack connected on contact frame',
        hypothesis='guard arrived late',
        uncertainty='none',
        encounters=[],
        change='adjust guard timing',
        plan=dict(objective='defend', tactic='time guard', verify='no damage', abandon_if='two hits'),
        designs=[],
        public_question=None,
        resume=True,
        renewal=dict(basis='new_tactic', replaces=None, difference='tighter timing'),
        false_alarms=false_alarms,
        strikes=strikes,
        counter_proposals=[],
    ))


def _incident_json(evidence_frame: int, *, strikes: list[dict], false_alarms: list[int]) -> str:
    return json.dumps(dict(
        state='danger',
        evidence_frame=evidence_frame,
        evidence='attack connected on contact frame',
        response_effect='guard late',
        next_test='press earlier',
        verify='no HP drop',
        false_alarms=false_alarms,
        strikes=strikes,
        designs=[],
        hook_proposals=[],
        counter_proposals=[],
    ))


def _r165_clip() -> tuple[Clip, Forecast, Strike]:
    """Reproduce r165 f11998 (move=91, 214905->215033ms) vs f12002 (214966ms, error=-67ms) on segment 79."""
    f11998 = Forecast(91, 11998, 214905, 215033, 0.2464, 1.0, False, 'prior_r165:motion:3826:3836')
    loss_12002 = Loss(frame=12002, at_ms=214966, confirmed_ms=215000, before=0.9625, after=0.85)
    trial_11998 = dict(
        frame=11998, policy=1, reason='timed_guard', move=91, control='mouse_right', companion=None,
        hold_ms=180, lead_ms=66, state='finished', presses={'mouse_right': 1},
    )
    clip = _make_clip(
        [
            (11950, 214060, 79), (11954, 214130, 79), (11958, 214198, 79), (11962, 214266, 79),
            (11975, 214500, 79), (11998, 214905, 79), (12002, 214966, 79), (12004, 215000, 79), (12010, 215120, 79),
        ],
        forecasts=(f11998,),
        losses={12002: loss_12002},
        trials=(trial_11998,),
        inputs=(Edge(214981, 1, 'mouse_right', True, 0, 0, 11998),),
    )
    strike = Strike.model_validate(_strike_dict(91, 11962, 12002))
    return clip, f11998, strike


def _r158_clip() -> tuple[Clip, Forecast, Forecast, Strike]:
    """Reproduce r158 move=83: stale f2170 (+567ms) + matching f2212 (+174ms, subject=268) vs f2231 (39041ms)."""
    f2170 = Forecast(83, 2170, 38013, 38474, 0.1816, 0.75, False, 'prior_a:motion:5937:5969')
    f2212 = Forecast(83, 2212, 38711, 38867, 0.2656, 1.0, False, 'prior_b:track:936:9127', subject=268)
    loss_2231 = Loss(frame=2231, at_ms=39041, confirmed_ms=39140, before=0.725, after=0.575)
    # Single boss re-IDed from subject=266 at windup (2180) to subject=268 at forecast (2212).
    subj_266 = Subject(266, 0.5, 0.5, 0.2, 0.3, 400, 1.0, 'moving', b'\x00' * 200)
    subj_268 = Subject(268, 0.5, 0.5, 0.2, 0.3, 400, 1.0, 'moving', b'\x00' * 200)
    clip = _make_clip(
        [
            (2150, 37680, 4), (2155, 37760, 4), (2160, 37840, 4), (2165, 37920, 4),
            (2170, 38013, 4), (2180, 38176, 4), (2202, 38539, 4),
            (2212, 38711, 4), (2222, 38873, 4), (2231, 39041, 4), (2237, 39140, 4),
        ],
        forecasts=(f2170, f2212),
        losses={2231: loss_2231},
        subjects_by_frame={2180: (subj_266,), 2212: (subj_268,)},
    )
    strike = Strike.model_validate(_strike_dict(83, 2180, 2231))
    return clip, f2170, f2212, strike


def test_episode_review_detects_r165_conflict_retries_to_resolve_and_fails_if_unresolved():
    clip, f11998, _ = _r165_clip()
    prompts: list[str] = []
    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)

    def resolve_on_retry(*, instructions, tool, prompt_text, images, cancel):
        prompts.append(prompt_text)
        alarms = [f11998.frame] if len(prompts) == 1 else []
        return _assessment_json(12010, strikes=[_strike_dict(91, 11962, 12002)], false_alarms=alarms)

    client._request_function = resolve_on_retry
    resolved = review_episode(client, clip, {'goal': 'defeat boss'}, {}, Event(), controls=['mouse_right'], move_ids=[91])
    assert len(prompts) == 2
    assert 'Contradictory strike and false_alarms labels' in prompts[1]
    assert '11998' in prompts[1] and 'move=91' in prompts[1]
    assert resolved.false_alarms == []
    assert resolved.strikes[0].move == 91

    # If the model never resolves the contradiction across all attempts, review_episode fails loudly.
    bad_prompts: list[str] = []
    client_bad = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)

    def always_conflict(*, instructions, tool, prompt_text, images, cancel):
        bad_prompts.append(prompt_text)
        return _assessment_json(12010, strikes=[_strike_dict(91, 11962, 12002)], false_alarms=[f11998.frame])

    client_bad._request_function = always_conflict
    with pytest.raises(ValueError, match='Contradictory strike and false_alarms labels'):
        review_episode(client_bad, clip, {'goal': 'defeat boss'}, {}, Event(), controls=['mouse_right'], move_ids=[91])
    assert len(bad_prompts) == 4


def test_incident_review_detects_r158_conflict_and_retries_to_resolve():
    clip, _, f2212, _ = _r158_clip()
    prompts: list[str] = []
    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)

    def resolve_on_retry(*, instructions, tool, prompt_text, images, cancel):
        prompts.append(prompt_text)
        alarms = [f2212.frame] if len(prompts) == 1 else []
        return _incident_json(2237, strikes=[_strike_dict(83, 2180, 2231)], false_alarms=alarms)

    client._request_function = resolve_on_retry
    result = analyze(client, clip, {'controls': ['ctrl'], 'move_catalog': [{'id': 83}]}, Event())
    assert len(prompts) == 2
    assert 'Contradictory strike and false_alarms labels' in prompts[1]
    assert '2212' in prompts[1] and 'move=83' in prompts[1]
    assert result.false_alarms == []


def test_motor_advance_quarantines_unresolved_conflicts_before_mutation_without_credit_or_pollution():
    # 1) Pure conflict (r165): checked BEFORE any mutation — revision, reviewed, and move 91 remain untouched.
    clip_165, f11998, strike_91 = _r165_clip()
    move_91 = _seed_move(91, f11998.source, 'move91')
    motor = MotorMemory(moves=[move_91], serial=91)
    before_dump = motor.model_dump()
    digest_165 = fingerprint(clip_165)

    rows = motor.advance(clip_165, [strike_91], digest_165, false_alarms=[f11998.frame])
    assert any(r.get('frame') == 11998 and r['status'] == 'conflicting_false_alarm' for r in rows)
    assert any(r.get('contact') == 12002 and r['status'] == 'conflicting_false_alarm' for r in rows)
    assert motor.model_dump() == before_dump

    # Because digest_165 was NOT burned on the pure-conflict rejection, a later resolved call succeeds cleanly.
    resolved_rows = motor.advance(clip_165, [strike_91], digest_165, false_alarms=[])
    assert resolved_rows[0]['error_ms'] == -67
    assert move_91.validated is True
    assert move_91.rejected == 0

    # 2) Mixed batch (r158 + unrelated impact alarm & clean move 105): conflicted move 83 gets ZERO credit,
    #    ZERO fallback to stale f2170 (no prediction_error!), and ZERO memory pollution; clean items proceed.
    clip_158, f2170, f2212, strike_83 = _r158_clip()
    imp_alarm = Forecast(None, 2222, 38873, 39020, 0.32, 1.0, False, source='impact', subject=1, impact_key='a' * 32)
    f_105 = Forecast(105, 2170, 38013, 38510, 0.7, 1.0, False, 'other:motion:1:2')
    clip_mixed = replace(clip_158, forecasts=(f2170, f2212, imp_alarm, f_105))
    move_83 = _seed_move(83, f2212.source, 'move83')
    move_105 = _seed_move(105, 'other:motion:1:2', 'move105')
    motor_m = MotorMemory(moves=[move_83, move_105], serial=105)
    before_83 = move_83.model_dump()

    other_strike = Strike.model_validate(_strike_dict(105, 2170, 2202, outcome='evade'))
    mixed_rows = motor_m.advance(
        clip_mixed, [strike_83, other_strike], fingerprint(clip_mixed), false_alarms=[f2212.frame, imp_alarm.frame],
    )
    assert move_83.model_dump() == before_83
    assert any(r.get('frame') == 2212 and r['status'] == 'conflicting_false_alarm' for r in mixed_rows)
    assert any(r.get('contact') == 2231 and r['status'] == 'conflicting_false_alarm' for r in mixed_rows)
    assert not any(r.get('timing_result') == 'prediction_error' for r in mixed_rows)
    assert imp_alarm.impact_key in motor_m.refuted_impacts
    assert move_105.validated is True
    assert move_105.residuals == [29]


def test_distinguishes_non_conflict_cases_across_move_segment_window_clarity_subjects_and_hypotheses():
    # Base frames on segment 1 and segment 2.
    specs = [
        (10, 1000, 1), (12, 1100, 1), (15, 1300, 1), (18, 1500, 1), (20, 1600, 1), (22, 1750, 1),
        (30, 2000, 2), (32, 2150, 2), (35, 2400, 2), (38, 2600, 2),
    ]
    base_strike = Strike.model_validate(_strike_dict(91, 10, 20))

    # 1) Different move (f.move=90 vs strike.move=91): NOT a conflict.
    f_other_move = Forecast(90, 18, 1500, 1620, 0.5, 1.0, False, 'prev:motion:1:2')
    assert strike_false_alarm_conflicts(_make_clip(specs, forecasts=(f_other_move,)), [base_strike], [18]) == []

    # 2) Different segment (f on seg 1, strike on seg 2): NOT a conflict.
    f_seg1 = Forecast(91, 18, 1500, 1620, 0.5, 1.0, False, 'prev:motion:1:2')
    strike_seg2 = Strike.model_validate(_strike_dict(91, 30, 35))
    assert strike_false_alarm_conflicts(_make_clip(specs, forecasts=(f_seg1,)), [strike_seg2], [18]) == []

    # 3) Wide timing error (> 240ms, like r158 f2170 alone) or forecast at/after contact: NOT a conflict.
    f_wide = Forecast(91, 12, 1100, 1300, 0.5, 1.0, False, 'prev:motion:1:2')       # error=+300ms > 240ms
    f_after = Forecast(91, 20, 1600, 1700, 0.5, 1.0, False, 'prev:motion:1:2')      # f.ms == contact_ms
    assert strike_false_alarm_conflicts(_make_clip(specs, forecasts=(f_wide, f_after)), [base_strike], [12, 20]) == []

    # 4) Unidentified move (move=None) or unclear strike (clear=False): NOT a conflict.
    f_match = Forecast(91, 18, 1500, 1620, 0.5, 1.0, False, 'prev:motion:1:2')
    strike_new = Strike.model_validate(_strike_dict(None, 10, 20))
    strike_unclear = Strike.model_validate(_strike_dict(91, 10, 20, clear=False))
    assert strike_false_alarm_conflicts(_make_clip(specs, forecasts=(f_match,)), [strike_new, strike_unclear], [18]) == []

    # 5) Anonymous provisional hypothesis (impact_key, move=None): NOT a conflict.
    f_imp = Forecast(None, 18, 1500, 1620, 0.5, 1.0, False, source='impact', subject=1, impact_key='b' * 32)
    assert strike_false_alarm_conflicts(_make_clip(specs, forecasts=(f_imp,)), [base_strike], [18]) == []

    # 6) Legitimate false alarm with no matching strike: NOT a conflict and still refuted in advance().
    move_91 = _seed_move(91, f_match.source, 'm91')
    motor = MotorMemory(moves=[move_91], serial=91)
    clip_legit = _make_clip(specs, forecasts=(f_match,))
    legit_rows = motor.advance(clip_legit, [], fingerprint(clip_legit), false_alarms=[18])
    assert legit_rows == [dict(move=91, frame=18, status='refuted', score=0.5)]
    assert move_91.rejected == 1

    # 7) Multi-forecast within <=240ms: unrefuted f_ok explains the strike so refuting f_alarm is NOT a conflict;
    #    refuting BOTH f_ok and f_alarm IS a conflict covering both frames.
    f_ok = Forecast(91, 15, 1300, 1590, 0.6, 1.0, False, 'prev1:motion:1:2')
    f_alarm = Forecast(91, 18, 1500, 1650, 0.5, 1.0, False, 'prev2:motion:1:2')
    clip_multi = _make_clip(specs, forecasts=(f_ok, f_alarm))
    assert strike_false_alarm_conflicts(clip_multi, [base_strike], [18]) == []
    both_conflicts = strike_false_alarm_conflicts(clip_multi, [base_strike], [15, 18])
    assert len(both_conflicts) == 1
    assert both_conflicts[0].conflicting_frames == (15, 18)

    # 8) Multi-subject: attacker subject=1 inside note.box stays tracked at f.frame while f fired on distinct subject=2.
    s1 = Subject(1, 0.4, 0.5, 0.2, 0.3, 400, 1.0, 'moving', b'\x00' * 200)
    s2 = Subject(2, 0.9, 0.5, 0.2, 0.3, 400, 1.0, 'moving', b'\x00' * 200)
    f_subj2 = Forecast(91, 18, 1500, 1620, 0.5, 1.0, False, 'prev:track:2:10', subject=2)
    f_subj1 = Forecast(91, 18, 1500, 1620, 0.5, 1.0, False, 'prev:track:1:10', subject=1)
    clip_two_subj = _make_clip(specs, forecasts=(f_subj2,), subjects_by_frame={10: (s1, s2), 18: (s1, s2)})
    assert strike_false_alarm_conflicts(clip_two_subj, [base_strike], [18]) == []
    clip_same_subj = _make_clip(specs, forecasts=(f_subj1,), subjects_by_frame={10: (s1, s2), 18: (s1, s2)})
    assert len(strike_false_alarm_conflicts(clip_same_subj, [base_strike], [18])) == 1

    # 9) Independent source rule: same-clip digest forecast is excluded from conflicts.
    clip_same_src = _make_clip(specs, forecasts=(Forecast(91, 18, 1500, 1620, 0.5, 1.0, False, 'clip_x:motion:1:2'),))
    assert strike_false_alarm_conflicts(clip_same_src, [base_strike], [18], digest='clip_x') == []
