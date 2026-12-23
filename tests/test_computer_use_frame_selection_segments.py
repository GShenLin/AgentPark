"""Portable segment-boundary and unsampled-loss regression tests for frame selection."""
from __future__ import annotations

from dataclasses import replace

from src.computer_use.fast_actor.learning.recording_types import Clip, Sample
from src.computer_use.fast_actor.learning.review import (
    Assessment,
    evidence_constraints,
    select_frames,
    timeline,
)
from src.computer_use.fast_actor.learning.strike_timing import loss_segment
from src.computer_use.realtime.anticipation import Prediction
from src.computer_use.realtime.move_clock import Forecast
from src.computer_use.realtime.phase_match import Study, View
from src.computer_use.realtime.resource_signal import Loss, ResourceHistory
from src.computer_use.realtime.trajectory import Motion


def _paired_drop_clip(holes: tuple[int, ...] = ()) -> Clip:
    """Segment 0 (F1..F12, 80..960ms) followed by Segment 1 (F30..F72, 1000..3170ms).

    F30..F33 run through ResourceHistory(0.06) to emit a real paired Loss(32, 1080, 1220, 1.0, 0.7)
    confirmed on F33 in segment 1, optionally omitting `holes` from recorded samples.
    """
    samples = [Sample(i, 80 * i, 1, b'', 1.0, None, Motion(), 0) for i in range(1, 13)]
    history = ResourceHistory(0.06)
    for fr in range(30, 73):
        ms = 1000 + (fr - 30) * 40 if fr < 33 else 1220 + (fr - 33) * 50
        level = 1.0 if fr < 32 else 0.7
        loss = history.observe(fr, ms, level)
        if fr not in holes:
            samples.append(Sample(fr, ms, 2, b'', level, loss, Motion(), 1))
    clip = Clip(tuple(samples), (), (), ())
    (onset,) = clip.discrete_losses
    assert onset == Loss(32, 1080, 1220, 1.0, 0.7)
    by_id = {s.frame: s for s in samples}
    assert by_id[33].loss == onset
    assert loss_segment(clip, by_id, onset) == 1
    return clip


def _inspect_timeline(clip: Clip, budget: int | None) -> list[int]:
    images, body, ids = timeline(clip, max_frames=budget)
    by_id = {s.frame: s for s in clip.samples}
    assert len(images) == len(ids) and body['displayed_frame_ids'] == sorted(ids)
    assert {clip.samples[0].frame, clip.samples[-1].frame} <= ids <= set(by_id)
    assert budget is None or len(ids) <= budget
    schema = Assessment.model_json_schema()
    evidence_constraints(ids, clip)(schema)
    assert set(schema['properties']['evidence_frame']['enum']) == ids
    if clip.discrete_losses and clip.discrete_losses[0].frame not in by_id:
        assert schema['properties']['designs']['maxItems'] == 0
    return sorted(ids)


def test_unsampled_paired_loss_stays_in_confirm_segment_across_all_budgets():
    for holes, expected_focus in (((), 32), ((32,), 31), ((30, 31, 32), 33)):
        clip = _paired_drop_clip(holes)
        focus = min((s for s in clip.samples if s.segment == 1), key=lambda s: (abs(s.ms - 1080), s.frame))
        assert focus.frame == expected_focus

        for cap in (10, 14, 18, None):
            ids = _inspect_timeline(clip, cap)
            previous_non_endpoint = [fid for fid in ids if 1 < fid <= 12]
            assert previous_non_endpoint == [], f'holes={holes} cap={cap} leaked seg0: {previous_non_endpoint}'
            assert expected_focus in ids
            for omitted in holes:
                assert omitted not in ids

        # Single event slot (cap=3) must keep endpoints + same-segment loss focus, never post-loss anchor.
        assert _inspect_timeline(clip, 3) == [1, expected_focus, 72]


def test_foreign_peak_frame_is_rejected_while_same_segment_peak_is_retained():
    base = _paired_drop_clip(())
    forecast = Forecast(3, 34, 1270, 1520, 0.9, 1.0, True, peak_frame=None)
    control = replace(base, forecasts=(forecast,))
    foreign_peak = replace(base, forecasts=(replace(forecast, peak_frame=6),))

    for cap in (10, 14, 18, None):
        prior = _inspect_timeline(control, cap)
        actual = _inspect_timeline(foreign_peak, cap)
        added_seg0 = [fid for fid in set(actual) - set(prior) if fid <= 12]
        assert added_seg0 == [], f'cap={cap} leaked foreign peak_frame into seg0: {added_seg0}'
        assert actual == prior

    # Positive control: a peak_frame in the same segment (seg 1, F47 @ 1920ms) is included.
    same_seg_peak = replace(base, forecasts=(replace(forecast, peak_frame=47),))
    prior_full = _inspect_timeline(control, None)
    actual_full = _inspect_timeline(same_seg_peak, None)
    assert 47 not in prior_full
    assert 47 in actual_full


def test_prediction_offsets_stay_within_prediction_segment_and_skip_unknown_frame():
    base = _paired_drop_clip(())
    # Prediction in seg 0 (F11 @ 880ms) has +400ms = 1280ms, closer to seg 1 F34 (1270ms) than seg 0 F12 (960ms).
    earlier_pred = replace(base, predictions=(Prediction(1, 11, 880, 0.9, None),))
    for cap in (10, 14, 18, None):
        prior = _inspect_timeline(base, cap)
        actual = _inspect_timeline(earlier_pred, cap)
        added_seg1 = [fid for fid in set(actual) - set(prior) if fid >= 30]
        assert added_seg1 == [], f'cap={cap} leaked earlier prediction into seg1: {added_seg1}'

    # Positive control: seg 0 prediction still keeps its own same-segment frames (F11, F12) under uncapped budget.
    full_actual = _inspect_timeline(earlier_pred, None)
    assert {11, 12} <= set(full_actual)

    # Positive control: seg 1 prediction (F38 @ 1470ms, +400ms = 1870ms -> F46) adds same-segment F46.
    seg1_pred = replace(base, predictions=(Prediction(1, 38, 1470, 0.9, None),))
    base_full = _inspect_timeline(base, None)
    seg1_full = _inspect_timeline(seg1_pred, None)
    assert 46 not in base_full
    assert 46 in seg1_full

    # Unknown prediction frame (not in clip.samples) must never fall back to searching the whole clip.
    unknown_pred = replace(base, predictions=(Prediction(1, 999, 560, 0.9, None),))
    assert _inspect_timeline(unknown_pred, None) == base_full


def test_study_burst_and_pressed_guard_segment_isolation_negative_and_positive():
    missing = _paired_drop_clip((32,))
    base_ids = _inspect_timeline(missing, None)
    poses_hex = '0' * 1200

    # 1) Study anchored on unsampled loss F32 (confirmed in seg 1 via F33) with lead_ms=500 -> 580ms (seg 0 range).
    study_seg1 = Study(
        frame=32,
        at_ms=1080,
        tested=1,
        passes=1,
        candidates=[View(subject=1, anchor=32, lead_ms=500, span_ms=200, poses=poses_hex, threshold=0.8, margin=0.1)],
    )
    study_ids = _inspect_timeline(replace(missing, studies=(study_seg1,)), None)
    assert [fid for fid in study_ids if 1 < fid <= 12] == []

    # Study with unknown frame (neither sampled nor confirmed) must not fall back to whole clip.
    study_unknown = Study(
        frame=999,
        at_ms=560,
        tested=1,
        passes=1,
        candidates=[View(subject=1, anchor=999, lead_ms=100, span_ms=200, poses=poses_hex, threshold=0.8, margin=0.1)],
    )
    assert _inspect_timeline(replace(missing, studies=(study_unknown,)), None) == base_ids

    # 2) Burst referencing seg 1 loss_frame=32 with foreign seg 0 frame=6 must NOT pull F6.
    foreign_burst = replace(missing, bursts=(dict(frame=6, loss_frame=32),))
    assert 6 not in _inspect_timeline(foreign_burst, None)
    # Positive control: same-segment burst frame=47 IS retained.
    same_burst = replace(missing, bursts=(dict(frame=47, loss_frame=32),))
    assert 47 not in base_ids
    assert 47 in _inspect_timeline(same_burst, None)

    # 3) Pressed guard in seg 0 with predicted_ms inside seg 1 (1280ms) must stay in seg 0.
    seg0_guard = dict(
        frame=11, policy=1, reason='timed_guard', move=1, predicted_ms=1280,
        control='j', state='finished', presses={'j': 1}, appointment_id=1,
    )
    guard_ids = _inspect_timeline(replace(missing, trials=(seg0_guard,)), None)
    assert [fid for fid in set(guard_ids) - set(base_ids) if fid >= 30] == []
    assert 11 in guard_ids

    # Pressed guard with unsampled frame=999 must not pull arbitrary clip-wide frames.
    unknown_guard = dict(
        frame=999, policy=1, reason='timed_guard', move=1, predicted_ms=560,
        control='j', state='finished', presses={'j': 1}, appointment_id=2,
    )
    assert _inspect_timeline(replace(missing, trials=(unknown_guard,)), None) == base_ids


def test_unsampled_loss_and_irregular_post_loss_transition_coexist_without_seg0_leak():
    # Seg 0: early frames 1..12 (80..960ms)
    # Seg 1: unsampled discrete loss onset F32 (1080ms), confirmed on F33 (1220ms)
    # Seg 2..5: sparse irregular post-loss transition (3000..7500ms)
    # Seg 6: late cluster (9000..9400ms)
    samples = [Sample(i, 80 * i, 1, b'', 1.0, None, Motion(), 0) for i in range(1, 13)]
    history = ResourceHistory(0.06)
    for fr, ms, level in (
        (30, 1000, 1.0),
        (31, 1040, 1.0),
        (32, 1080, 0.7),  # omitted onset
        (33, 1220, 0.7),  # confirming sample in seg 1
        (34, 1270, 0.7),
        (35, 1320, 0.7),
    ):
        loss = history.observe(fr, ms, level)
        if fr != 32:
            samples.append(Sample(fr, ms, 2, b'', level, loss, Motion(), 1))
    transition = [(50, 3000, 2), (60, 4800, 3), (70, 6200, 4), (80, 7500, 5)]
    late = [(90 + i, 9000 + i * 80, 6) for i in range(6)]
    for fr, ms, seg in transition + late:
        samples.append(Sample(fr, ms, 2, b'', 0.7, None, Motion(), seg))
    clip = Clip(tuple(samples), (), (), ())
    transition_ids = {fr for fr, _, _ in transition}

    for cap in (18, 10, None):
        ids = _inspect_timeline(clip, cap)
        assert [fid for fid in ids if 1 < fid <= 12] == []
        assert 31 in ids and 32 not in ids
        assert set(ids) & transition_ids, f'cap={cap} lost post-loss transition frames: {ids}'
        chosen = select_frames(clip, max_frames=cap)
        assert [s.frame for s in chosen] == ids

    # Under single event slot (cap=3), discrete-loss fallback F31 wins over post-loss anchor.
    assert _inspect_timeline(clip, 3) == [1, 31, 95]


def _short_tail_clip(span_ms: int, *, middle_frames: tuple[int, ...] = (27, 30, 33),
                     loss: bool = True) -> Clip:
    """Formal ResourceHistory(0.06) clip with optional sub-second middle segment after F20 loss."""
    samples: list[Sample] = []
    history = ResourceHistory(0.06)
    for fid in range(1, 22):
        level = 0.8 if fid < 20 or not loss else 0.5
        samples.append(Sample(fid, fid * 50, 1, b'', level, history.observe(fid, fid * 50, level), Motion(), 0))
    for fid in middle_frames:
        samples.append(Sample(fid, fid * 50, 1, b'', None, None, Motion(), 1))
    samples.append(Sample(40, 1000 + span_ms, 1, b'', None, None, Motion(), 2 if middle_frames else 1))
    clip = Clip(tuple(samples), (), (), ())
    expected_losses = [(20, 1000, 1050)] if loss else []
    assert [(l.frame, l.at_ms, l.confirmed_ms) for l in clip.losses] == expected_losses
    return clip


def test_sub_second_post_loss_middle_segment_is_preserved_without_duration_cliff():
    # No hard 1000ms cutoff: 900ms and 999ms retain middle segment identically to 1000ms and 1001ms.
    middle = {27, 30, 33}
    for span in (900, 999, 1000, 1001):
        clip = _short_tail_clip(span)
        by_id = {s.frame: s for s in clip.samples}
        for cap in (18, 14, 10, None):
            ids = _inspect_timeline(clip, cap)
            assert {1, 20, 40} <= set(ids)
            assert middle <= set(ids), f'span={span} cap={cap} dropped middle segment: {ids}'
            chosen = select_frames(clip, max_frames=cap)
            assert [s.segment for s in chosen] == [by_id[fid].segment for fid in ids]

    # Single real interior frame (e.g. only F27 @ 1350ms in a 600ms tail) is kept without forcing 3 frames.
    single_mid = _short_tail_clip(600, middle_frames=(27,))
    for cap in (18, 10, None):
        ids = _inspect_timeline(single_mid, cap)
        assert {1, 20, 27, 40} <= set(ids)

    # No interior frames between last loss and clip end (and zero-span loss on last frame): zero fabrication.
    no_interior = Clip(
        tuple(s for s in _short_tail_clip(600, middle_frames=()).samples if s.frame != 21 or s.loss is not None),
        (), (), (),
    )
    for cap in (18, 10, None):
        ids = _inspect_timeline(no_interior, cap)
        assert {1, 20, 40} <= set(ids) <= {s.frame for s in no_interior.samples}

    zero_span_samples = [Sample(i, i * 50, 1, b'', 0.8, None, Motion(), 0) for i in range(1, 20)]
    zero_span_samples.append(Sample(20, 1000, 1, b'', 0.5, Loss(20, 1000, 1000, 0.8, 0.5), Motion(), 0))
    zero_span = Clip(tuple(zero_span_samples), (), (), ())
    assert {1, 20} <= set(_inspect_timeline(zero_span, 10))


def test_short_tail_never_displaces_core_pressed_losses_or_unsampled_single_slot():
    # 1) Dense 300ms short tail under over-budget core pressure (10 discrete losses + 2 pressed on cap=10):
    #    core endpoints + guaranteed pressed + discrete losses keep all 10 slots.
    fids = list(range(1, 107))
    loss_ids = [10 * i for i in range(1, 11)]  # 10, 20, ..., 100 (tail 101..106 is 300ms)
    loss_map = {fid: Loss(fid, fid * 50, fid * 50, 1.0, 0.3) for fid in loss_ids}
    samples = tuple(Sample(fid, fid * 50, 1, b'', 0.7, loss_map.get(fid), Motion(), 0) for fid in fids)
    fcs = (
        Forecast(1, 25, 1250, 1450, 0.9, 1.0, True),
        Forecast(2, 55, 2750, 2950, 0.9, 1.0, True),
    )
    trials = tuple(
        dict(frame=f.frame, policy=1, reason='timed_guard', move=f.move, predicted_ms=f.contact_ms,
             control='j', state='finished', presses={'j': 1}, appointment_id=f.move)
        for f in fcs
    )
    clip_ov = Clip(samples, (), (), trials, forecasts=fcs)
    ids_ov = _inspect_timeline(clip_ov, 10)
    assert len(ids_ov) == 10 and {1, 106} <= set(ids_ov)
    assert set(ids_ov) & {25, 55}
    assert len(set(ids_ov) & set(loss_ids)) == 7
    assert not (set(ids_ov) & {101, 102, 103, 104, 105})

    # 2) Unsampled discrete loss with short 600ms tail and single event slot (cap=3):
    #    same-segment fallback F31 still wins over post-loss midpoint anchor.
    full = _paired_drop_clip((32,))
    short_unsampled = replace(full, samples=tuple(s for s in full.samples if s.frame <= 42))
    assert short_unsampled.samples[-1].ms - short_unsampled.discrete_losses[0].at_ms == 590
    assert _inspect_timeline(short_unsampled, 3) == [1, 31, 42]
    assert [fid for fid in _inspect_timeline(short_unsampled, 10) if 1 < fid <= 12] == []

