"""Pure synthetic regressions for disputed strike evidence retention, same-source retryability, and peak-frame subjects."""
from __future__ import annotations

from dataclasses import replace
from itertools import permutations
from threading import Event

import cv2
import numpy as np

from src.computer_use.fast_actor.learning.incident_review import analyze
from src.computer_use.fast_actor.learning.motor_learning import MotorMemory
from src.computer_use.fast_actor.learning.recording_types import Clip, Edge, Sample
from src.computer_use.fast_actor.learning.replay import fingerprint
from src.computer_use.fast_actor.learning.review import review_episode
from src.computer_use.fast_actor.learning.strike_attribution import attribute_strike_batch
from src.computer_use.fast_actor.learning.strike_conflicts import strike_false_alarm_conflicts
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.move_clock import Forecast, GuardPlan, Move, MoveClock, Strike
from src.computer_use.realtime.phase_match import NamedView, Study, View
from src.computer_use.realtime.replay_kernel import propose_timing
from src.computer_use.realtime.resource_signal import ResourceHistory
from src.computer_use.realtime.subject_tracks import Subject
from src.computer_use.realtime.trajectory import Motion

from tests.test_computer_use_named_peak_frame import _make_samples
from tests.test_computer_use_strike_false_alarm_conflict import (
    _assessment_json,
    _incident_json,
    _r165_clip,
    _seed_move as _r165_seed_move,
)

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


def _strike(move: int | None, windup: int, contact: int, *, outcome: str = 'hit', clear: bool = True) -> Strike:
    return Strike(
        move=move, name='synthetic_move', windup=windup, contact=contact,
        box=dict(left=250, top=100, right=780, bottom=890),
        outcome=outcome, evidence='synthetic verification', clear=clear,
    )


def _scene_clip(*, loss_frames: tuple[int, ...] = (18,), press_ms: int = 1575, with_studies: bool = False) -> Clip:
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
        frame=10, policy=3, reason='timed_guard', move=83,
        control='q', companion='e', hold_ms=130, lead_ms=40,
        state='finished', presses={'q': 1, 'e': 1},
    )
    f83 = Forecast(83, 10, 1300, 1600, 0.7, 1.0, False, 'prior_clip:track:1:1', subject=41)
    f91 = Forecast(91, 14, 1420, 1540, 0.7, 1.0, False, 'other:track:1:1', subject=2)
    edges = tuple(
        Edge(ms, 3, key, down, 0, 0, 10 if down else None, False, 'reflex:timed_guard')
        for ms, key, down in (
            (press_ms - 5, 'e', True), (press_ms, 'q', True),
            (press_ms + 130, 'q', False), (press_ms + 132, 'e', False),
        )
    )
    clip = Clip(tuple(samples), edges, (), (trial,), forecasts=(f83, f91))
    if with_studies:
        resp = ResponseWindow.model_validate(_PLAN.model_dump(include=set(ResponseWindow.model_fields)))
        studies = []
        for loss in clip.discrete_losses:
            ev = ImpactEvidence(key=f'{loss.frame:032x}', response=resp, before=loss.before, after=loss.after, reaction_ms=18)
            view = View(subject=1, anchor=9, lead_ms=loss.at_ms - 1270, span_ms=120, poses='12' * 600, threshold=0.3, margin=0.05)
            prop = TimingProposal.model_validate(propose_timing(ev.model_dump(), [view.model_dump()]))
            studies.append(Study(frame=loss.frame, at_ms=loss.at_ms, tested=1, passes=1, candidates=[view], timing=prop))
        clip = replace(clip, studies=tuple(studies))
    return clip


def _run(clip: Clip, notes: list[Strike], *, alarms: tuple[int, ...] = ()):
    moves = {83: _seed_move(83), 91: _seed_move(91, 'other:track:1:1')}
    engine = MotorMemory(moves=list(moves.values()), serial=91)
    digest = fingerprint(clip)
    before = engine.model_dump()
    rows = engine.advance(clip, list(notes), digest, false_alarms=alarms)
    return engine, moves, rows, before, digest


def test_opposite_outcomes_with_false_alarm_require_correction_and_same_source_alarm_preserves_retry():
    # 1) Opposite outcomes on same clear named strike + false_alarm must fail BOTH review_episode & analyze validation
    #    in either order, and direct advance must quarantine without refuting or burning reviewed.
    clip, forecast, correct = _r165_clip()
    opposite = correct.model_copy(update={'outcome': 'perfect'})
    for kind in ('episode', 'incident'):
        for first in ([correct, opposite], [opposite, correct]):
            calls: list[str] = []
            client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)

            def reply(*, prompt_text, _calls=calls, _first=first, _kind=kind, **kwargs):
                _calls.append(prompt_text)
                lines, alarms = (_first, [forecast.frame]) if len(_calls) == 1 else ([correct], [])
                payload = _assessment_json if _kind == 'episode' else _incident_json
                return payload(12010, strikes=[s.model_dump() for s in lines], false_alarms=alarms)

            client._request_function = reply
            res = (
                review_episode(client, clip, {'goal': 'defend'}, {}, Event(), controls=['mouse_right'], move_ids=[91])
                if kind == 'episode'
                else analyze(client, clip, {'controls': ['mouse_right'], 'move_catalog': [{'id': 91}]}, Event())
            )
            assert len(calls) == 2 and res.false_alarms == [] and [s.outcome for s in res.strikes] == ['hit']

            move = _r165_seed_move(91, forecast.source)
            mem = MotorMemory(moves=[move], serial=91)
            digest = fingerprint(clip)
            before = mem.model_dump()
            rows = mem.advance(clip, first, digest, false_alarms=[forecast.frame])
            assert any(r.get('status') == 'conflicting_false_alarm' for r in rows)
            assert mem.model_dump() == before and move.rejected == 0 and digest not in mem.reviewed
            assert mem.advance(clip, [correct], digest, false_alarms=[])

    # 2) Pure conflict + non-actionable same_source_clip alarm must NOT burn revision/reviewed; independent alarm does.
    clean = _scene_clip(loss_frames=())
    digest = fingerprint(clean)
    same_src_clip = replace(clean, forecasts=(clean.forecasts[0], replace(clean.forecasts[1], source=f'{digest}:track:1:1')))
    n83 = _strike(83, 10, 20, outcome='perfect')
    eng_s, _, _, before_s, d_s = _run(same_src_clip, [n83], alarms=(10, 14))
    assert eng_s.model_dump() == before_s and eng_s.revision == 0 and d_s not in eng_s.reviewed
    assert eng_s.advance(same_src_clip, [n83], d_s, false_alarms=())

    eng_i, moves_i, _, _, d_i = _run(clean, [_strike(83, 10, 20, outcome='hit'), n83], alarms=(10, 14))
    assert moves_i[83].rejected == 3 and moves_i[91].rejected == 4 and d_i in eng_i.reviewed

    eng_m, moves_m, _, _, d_m = _run(clean, [_strike(83, 10, 20, outcome='hit'), n83, _strike(91, 14, 26, outcome='guard')], alarms=(10,))
    assert moves_m[83].rejected == 3 and len(moves_m[91].prefixes) == 1 and d_m in eng_m.reviewed


def test_conflicted_exact_loss_never_transfers_to_neighbor_while_controls_stay_intact():
    exact91 = _strike(91, 10, 18, outcome='hit')
    later83 = _strike(83, 11, 20, outcome='hit')

    # 1) Conflicted exact f18 loss cannot transfer to f20 for press=1575 or press=1515, with copies or any order.
    for press in (1575, 1515):
        clip = _scene_clip(loss_frames=(18,), press_ms=press, with_studies=True)
        for ordered in permutations([exact91, later83]):
            _, moves, rows, _, _ = _run(clip, list(ordered), alarms=(14,))
            assert moves[83].residuals == [99, 51] and moves[83].trials == [] and moves[83].exposures == []
            assert moves[83].timing_experiments == [] and moves[83].experiment(_PLAN) == 60
            assert moves[91].timing_experiments == [] and moves[91].rejected == 3
            assert next(r for r in rows if r.get('status') == 'guard_audit')['finding'] == 'ambiguous_or_no_hit'

    clip_copy = _scene_clip(loss_frames=(18,), press_ms=1575, with_studies=True)
    for ordered in ([later83, exact91, exact91.model_copy()], [exact91, later83, exact91.model_copy()]):
        _, moves, _, _, _ = _run(clip_copy, ordered, alarms=(14,))
        assert moves[83].residuals == [99, 51] and moves[83].timing_experiments == [] and moves[91].rejected == 3

    # 2) Controls: own f20 loss, clean two moves, unknown/unclear f18, and outside-window strike all work properly.
    _, moves_own, _, _, _ = _run(_scene_clip(loss_frames=(18, 20), with_studies=True), [exact91, later83], alarms=(14,))
    assert [int(e.key, 16) for e in moves_own[83].timing_experiments] == [20]
    assert moves_own[83].residuals == [99, 51, 0] and [(t.result, t.actual_ms) for t in moves_own[83].trials] == [('hit', 25)]

    _, moves_clean, _, _, _ = _run(clip_copy, [exact91, later83])
    assert [int(e.key, 16) for e in moves_clean[91].timing_experiments] == [18]
    assert moves_clean[83].timing_experiments == [] and [(t.result, t.actual_ms) for t in moves_clean[83].trials] == [('hit', 25)]

    for bogus in (_strike(999, 10, 18, outcome='hit'), exact91.model_copy(update={'clear': False})):
        _, moves_b, _, _, _ = _run(clip_copy, [bogus, later83])
        assert [int(e.key, 16) for e in moves_b[83].timing_experiments] == [18] and moves_b[83].residuals == [99, 51, -60]


def test_disputed_exact_forecast_blocks_transfer_to_weaker_neighbor_in_all_orders():
    clean = _scene_clip(loss_frames=())
    direct = replace(clean, forecasts=(replace(clean.forecasts[0], contact_ms=1540),))
    disputed = [_strike(83, 10, 18, outcome='hit'), _strike(83, 10, 18, outcome='perfect')]
    later = _strike(83, 11, 20, outcome='perfect')

    # All 6 permutations: disputed exact f18 blocks f10 transfer; later still learns visually (prefix=1).
    for perm in permutations([*disputed, later]):
        _, moves, _, _, _ = _run(direct, list(perm))
        assert moves[83].residuals == [99, 51] and moves[83].trials == [] and moves[83].exposures == []
        assert moves[83].experiment(_PLAN) == 60 and len(moves[83].prefixes) == 1

    # Controls: alone later gets f10; exact f10 for later wins cleanly; separate exact second forecast wins cleanly.
    _, moves_only, _, _, _ = _run(direct, [later])
    assert [(t.result, t.actual_ms) for t in moves_only[83].trials] == [('perfect', 25)] and moves_only[83].residuals == [99, 51, 60]

    _, moves_exact, _, _, _ = _run(replace(clean, forecasts=(clean.forecasts[0],)), [*disputed, later])
    assert [(t.result, t.actual_ms) for t in moves_exact[83].trials] == [('perfect', 25)] and moves_exact[83].residuals == [99, 51, 0]

    second = replace(clean.forecasts[0], frame=15, ms=1450)
    two = replace(
        direct,
        forecasts=(*direct.forecasts, second),
        inputs=tuple(replace(e, prediction_frame=15 if e.down else None) for e in direct.inputs),
        trials=(dict(direct.trials[0], frame=15, predicted_ms=1600),),
    )
    _, moves_two, _, _, _ = _run(two, [*disputed, later])
    assert [(t.result, t.actual_ms) for t in moves_two[83].trials] == [('perfect', 25)] and moves_two[83].residuals == [99, 51, 0]


def test_real_move_clock_peak_frame_distinguishes_simultaneous_subjects_when_decision_frame_drops():
    def build_and_run(*, mode: str, outcome: str, alarm: bool, drop_peak_sample: bool = False):
        inside = _make_samples(31, present_through=30, seed=41, subject_id=1)
        other = _make_samples(31, present_through=6, seed=18, subject_id=41)
        tracker = ResourceHistory(0.06)
        samples = []
        for i, row in enumerate(inside):
            subjects = tuple(row.subjects) if mode == 'both' or i != 7 else ()
            if i <= 6:
                subjects += (replace(other[i].subjects[0], x=0.91),)
            level = 0.7 if outcome == 'hit' and i >= 15 else 0.9
            samples.append(replace(row, subjects=subjects, level=level, loss=tracker.observe(row.frame, row.ms, level)))
        source = inside if mode == 'own' else other
        view = NamedView(
            subject=31, anchor=999, lead_ms=360, span_ms=240,
            poses=b''.join(source[i].subjects[0].views for i in (0, 3, 6)).hex(),
            threshold=0.85, margin=0.3, source='prior:track:31:999', verified=False,
        )
        move = Move(number=83, name='arc', prefixes=[], views=[view], residuals=[0], recent_outcomes=[True, False])
        clock = MoveClock([move])
        f, = (x for s in samples if (x := clock.observe(s.frame, s.ms, s.segment, s.decode(), s.subjects)))
        assert (f.frame, f.peak_frame, f.contact_ms, f.subject) == (121, 118, 600, 1 if mode == 'own' else 41)
        if drop_peak_sample:
            # Remove subject evidence on peak frame (no simultaneous observation anywhere) -> must NOT fabricate!
            samples = [replace(s, subjects=()) if s.frame == 118 else s for s in samples]
        trial = dict(
            frame=f.frame, policy=1, reason='timed_guard', move=f.move, control='q', companion=None,
            hold_ms=130, lead_ms=25, predicted_ms=f.contact_ms, state='finished', presses={'q': 1},
        )
        inputs = (Edge(575, 1, 'q', True, 0, 0, f.frame, False, 'reflex:timed_guard'), Edge(705, 1, 'q', False, 0, 0))
        clip = Clip(tuple(samples), inputs, (), (trial,), forecasts=(f,))
        note = Strike(
            move=83, name='arc', windup=118, contact=145, outcome=outcome, clear=True,
            evidence='left track attacks', box=dict(left=250, top=100, right=780, bottom=890),
        )
        alarms = [f.frame] if alarm else []
        digest = fingerprint(clip)
        conflicts = strike_false_alarm_conflicts(clip, [note], alarms, known_moves={83: move}, digest=digest)
        motor = MotorMemory(moves=[move], serial=83)
        motor.advance(clip, [note], digest, false_alarms=alarms)
        return move, conflicts

    for outcome in ('perfect', 'hit'):
        # 1) Both subjects at peak f118, tracking drops at decision f121: excluded for subject=41, accepted for subject=1.
        for mode in ('drop', 'both'):
            move_no_al, conf_no_al = build_and_run(mode=mode, outcome=outcome, alarm=False)
            assert not move_no_al.views[0].verified and not move_no_al.validated
            assert move_no_al.trials == [] and move_no_al.exposures == [] and move_no_al.residuals == [0]
            assert conf_no_al == []

            move_al, conf_al = build_and_run(mode=mode, outcome=outcome, alarm=True)
            assert conf_al == [] and move_al.rejected == 1 and not move_al.validated and move_al.trials == []

        move_own, _ = build_and_run(mode='own', outcome=outcome, alarm=False)
        assert move_own.views[0].verified and move_own.validated and [(t.result, t.actual_ms) for t in move_own.trials] == [(outcome, 25)]

        move_own_al, conf_own_al = build_and_run(mode='own', outcome=outcome, alarm=True)
        assert len(conf_own_al) == 1 and move_own_al.rejected == 0 and not move_own_al.validated

    # 2) Missing simultaneous observation at peak frame (and empty decision frame) must NOT fabricate distinctness.
    move_missing, _ = build_and_run(mode='drop', outcome='perfect', alarm=False, drop_peak_sample=True)
    assert move_missing.views[0].verified and [(t.result, t.actual_ms) for t in move_missing.trials] == [('perfect', 25)]

    # 3) Re-ID counter-example at peak_frame: subject 1 at windup disappears and only 41 appears at peak/decision ->
    #    never observed simultaneously, so must NOT reject purely on different track IDs.
    base = _scene_clip(loss_frames=())
    t1 = Subject(1, 0.4, 0.5, 400, 0.2, 0.0, 1.0, 'moving', bytes(200))
    t41 = replace(t1, number=41, x=0.4)
    reid_samples = tuple(
        replace(s, subjects=(t41,) if s.frame in (10, 11) else (t1,))
        for s in base.samples
    )
    reid_f = replace(base.forecasts[0], frame=11, ms=1330, peak_frame=10, subject=41, contact_ms=1600)
    reid_clip = replace(
        base,
        samples=reid_samples,
        forecasts=(reid_f,),
        inputs=tuple(replace(e, prediction_frame=11 if e.down else None) for e in base.inputs),
        trials=(dict(base.trials[0], frame=11),),
    )
    _, moves_reid, _, _, _ = _run(reid_clip, [_strike(83, 9, 20, outcome='perfect')])
    assert [(t.result, t.actual_ms) for t in moves_reid[83].trials] == [('perfect', 25)]


def test_disputed_strike_blocks_multiple_named_impact_and_conflict_forecasts_without_consumption():
    base = _scene_clip(loss_frames=(), press_ms=1515)
    f10 = replace(base.forecasts[0], frame=10, ms=1300, contact_ms=1540)
    f15_base = replace(f10, frame=15, ms=1450)
    disputed = [_strike(83, 10, 18, outcome='hit'), _strike(83, 10, 18, outcome='perfect')]
    later = _strike(83, 11, 20, outcome='perfect')
    notes = [*disputed, later]
    inputs_f15 = tuple(replace(e, prediction_frame=15 if e.down else None) for e in base.inputs)

    # 1) Named phase: disputed f18 blocks BOTH f10(1540) and f15(1540/1545) in both forecast orders & all 6 permutations;
    #    clean f20 still keeps independent visual learning (prefix=1) and strictly wins f15(1600) control.
    for target_ms in (1540, 1545, 1600):
        f15 = replace(f15_base, contact_ms=target_ms)
        for pair in ((f10, f15), (f15, f10)):
            clip = replace(
                base,
                forecasts=pair,
                inputs=inputs_f15,
                trials=(dict(base.trials[0], frame=15, predicted_ms=target_ms),),
            )
            frames = {s.frame: s for s in clip.samples}
            for order in permutations(notes):
                batch = attribute_strike_batch(clip, frames, order)
                owners = {k: order[v].contact for k, v in batch.forecast_owners.items()}
                assert owners == ({15: 20} if target_ms == 1600 else {})
                assert batch.contested_forecasts == ({10} if target_ms == 1600 else {10, 15})
            _, moves, rows, _, _ = _run(clip, notes)
            assert len(moves[83].prefixes) == 1 and moves[83].exposures == []
            if target_ms == 1600:
                assert moves[83].residuals == [99, 51, 0] and moves[83].experiment(_PLAN) == 85
                assert [(t.result, t.actual_ms) for t in moves[83].trials] == [('perfect', 85)]
            else:
                assert moves[83].residuals == [99, 51] and moves[83].experiment(_PLAN) == 60
                assert moves[83].trials == [] and moves[83].recent_outcomes == [True, True, False, False, False]
                assert next(r for r in rows if r.get('status') == 'guard_audit')['finding'] == 'ambiguous_or_no_hit'

    # 2) Cross-phase (named f10 + anonymous impact f15): blocking named f10 must NOT consume the blocker for impact f15.
    for target_ms in (1540, 1545, 1600):
        f15_imp = Forecast(None, 15, 1450, target_ms, 0.7, 1.0, False, 'impact', subject=41, impact_key='a' * 32)
        clip_imp = replace(
            base,
            forecasts=(f10, f15_imp),
            inputs=inputs_f15,
            trials=(dict(base.trials[0], frame=15, move=None, impact_key='a' * 32, predicted_ms=target_ms),),
        )
        batch_imp = attribute_strike_batch(clip_imp, {s.frame: s for s in clip_imp.samples}, notes)
        _, moves_imp, _, _, _ = _run(clip_imp, notes)
        assert len(moves_imp[83].prefixes) == 1
        if target_ms == 1600:
            assert batch_imp.forecast_owners == {15: 2} and batch_imp.contested_forecasts == {10}
            assert [(t.result, t.actual_ms) for t in moves_imp[83].trials] == [('perfect', 85)]
        else:
            assert batch_imp.forecast_owners == {} and batch_imp.contested_forecasts == {10, 15}
            assert moves_imp[83].trials == [] and moves_imp[83].experiment(_PLAN) == 60

    # 3) False-alarm validation no-bypass: disputed f18 blocks BOTH unrefuted f10(1540) and unrefuted f15(1545),
    #    so clean f20 cannot use f15(1545) as an explanation to bypass an alarm on f16(1600).
    f15_disp = replace(f15_base, contact_ms=1545)
    f16_alarm = replace(f10, frame=16, ms=1480, contact_ms=1600)
    clip_al = replace(base, forecasts=(f10, f15_disp, f16_alarm))
    for order in permutations(notes):
        conflicts = strike_false_alarm_conflicts(clip_al, order, [16])
        assert len(conflicts) == 1 and conflicts[0].forecast_frame == 16 and conflicts[0].contact == 20
    _, moves_al, rows_al, _, _ = _run(clip_al, notes, alarms=(16,))
    assert moves_al[83].rejected == 3 and moves_al[83].trials == []
    assert any(r.get('status') == 'conflicting_false_alarm' and r.get('frame') == 16 for r in rows_al)

    # 4) guard_audit no-bypass on hit + discrete loss at f20: contested f15(1545) writes no exposure, f15(1600) writes same_move.
    hit_clip = _scene_clip(loss_frames=(20,), press_ms=1515)
    hit_notes = [*disputed, _strike(83, 11, 20, outcome='hit')]
    for target_ms, expect_finding in ((1545, 'ambiguous_or_no_hit'), (1600, 'same_move')):
        f15_h = replace(f15_base, contact_ms=target_ms)
        c_h = replace(
            hit_clip,
            forecasts=(f10, f15_h),
            inputs=inputs_f15,
            trials=(dict(hit_clip.trials[0], frame=15, predicted_ms=target_ms),),
        )
        _, moves_h, rows_h, _, _ = _run(c_h, hit_notes)
        assert next(r for r in rows_h if r.get('status') == 'guard_audit')['finding'] == expect_finding
        assert [(e.actual_ms, e.same_move) for e in moves_h[83].exposures] == ([] if target_ms == 1545 else [(85, True)])
