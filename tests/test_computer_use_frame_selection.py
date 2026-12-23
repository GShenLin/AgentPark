"""Portable synthetic tests for tiered frame selection across full, 18, 14, 10, and retry review budgets."""
from __future__ import annotations

import json
from threading import Event

import pytest

from src.computer_use.fast_actor.learning.contracts import Stage, TerminalEvidence
from src.computer_use.fast_actor.learning.guard_evidence import GuardEvidenceIndex
from src.computer_use.fast_actor.learning.recording_types import Clip, Edge, Sample
from src.computer_use.fast_actor.learning.review import (
    Assessment,
    Renewal,
    evidence_constraints,
    review_candidates,
    review_episode,
    select_frames,
    timeline,
)
from src.computer_use.realtime.move_clock import Forecast
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.trajectory import Motion
from src.providers.curl_transport import CurlTransportError


def _samples(frame_ids, *, step_ms: int = 50, losses: dict[int, Loss] | None = None,
             segments: dict[int, int] | None = None, ms_map: dict[int, int] | None = None) -> tuple[Sample, ...]:
    losses = losses or {}
    segments = segments or {}
    ms_map = ms_map or {}
    return tuple(
        Sample(
            fid,
            ms_map.get(fid, fid * step_ms),
            1,
            b'',
            0.5,
            losses.get(fid),
            Motion(),
            segments.get(fid, 0),
        )
        for fid in frame_ids
    )


def _check_invariants(clip: Clip, cap: int | None):
    images, payload, ids = timeline(clip, max_frames=cap)
    visible = {s.frame for s in clip.samples}
    ends = {clip.samples[0].frame, clip.samples[-1].frame}
    assert len(images) == len(ids) == len(payload['displayed_frame_ids'])
    assert sorted(ids) == payload['displayed_frame_ids']
    assert ids <= visible
    if cap is not None:
        assert len(ids) <= cap
    if cap is None or cap >= 2:
        assert ends <= ids
    schema = Assessment.model_json_schema()
    evidence_constraints(ids, clip)(schema)
    allowed = set(schema['properties']['false_alarms']['items'].get('enum', []))
    listed = {row['frame'] for row in payload['candidate_phases']}
    assert allowed <= listed <= ids
    return payload, ids


def test_compact_10_and_retry_preserve_discrete_onsets_and_unique_pressed_candidate():
    # Dense combat clip with 4 discrete losses, heavy windup/burst/predicted-contact distractors,
    # and a single verified primary-pressed candidate coinciding with the 3rd discrete loss.
    frame_ids = list(range(1, 201))
    loss_frames = (40, 80, 120, 160)
    loss_map = {fid: Loss(fid, fid * 50, fid * 50, 1.0, 0.25) for fid in loss_frames}
    samples = _samples(frame_ids, losses=loss_map)

    # Forecast on f120 has predicted contact at f126 (6300ms); primary press lands on 'j'.
    forecasts = (Forecast(7, 120, 6000, 6300, 0.92, 1.0, True),)
    trials = (
        dict(
            frame=120, policy=1, reason='timed_guard', move=7, predicted_ms=6300,
            control='j', companion='q', state='finished', presses={'q': 1, 'j': 1}, appointment_id=1,
        ),
    )
    bursts = tuple(dict(frame=fid - 6, loss_frame=fid) for fid in loss_frames)
    clip = Clip(samples, (Edge(6180, 1, 'j', True, 0, 0), Edge(6310, 1, 'j', False, 0, 0)),
                (), trials, forecasts=forecasts, bursts=bursts)

    for cap in (10, 14, 18, None):
        payload, ids = _check_invariants(clip, cap)
        assert set(loss_frames) <= ids
        pressed_rows = [row for row in payload['candidate_phases'] if row['guard_pressed']]
        assert [row['frame'] for row in pressed_rows] == [120]

    # Exercise actual review_episode 18 -> 10 retry path on CurlTransportError.
    seen_caps: list[int] = []
    seen_payloads: list[dict] = []

    class RetryClient:
        def structured_review(self, name, model, instructions, description, *, images, prompt_text, cancel, constrain, validate):
            data = json.loads(prompt_text)
            seen_caps.append(len(images))
            seen_payloads.append(data)
            if len(seen_caps) == 1:
                raise CurlTransportError('simulated 18-frame timeout')
            assessment = Assessment(
                outcome='uncertain',
                evidence_frame=120,
                evidence='Observed discrete onset and primary guard response.',
                hypothesis='Primary guard landed on f120.',
                uncertainty='Need follow-up verification.',
                encounters=[],
                change='Keep current lead.',
                plan=Stage(
                    objective='Verify follow-up timing.',
                    tactic='Keep current lead.',
                    verify='Check next round contact.',
                    abandon_if='Drop if hit persists.',
                ),
                designs=[],
                public_question=None,
                resume=True,
                terminal_evidence=TerminalEvidence(
                    state='ongoing_or_cutoff', source='displayed_frame', frame=200,
                    visible_fact='Clip ended during active play.',
                ),
                renewal=Renewal(basis='new_evidence', replaces=None, difference='Initial test.'),
            )
            validate(assessment)
            return assessment

    result = review_episode(RetryClient(), clip, {}, {}, Event(), controls=['j', 'q'], move_ids=[7])
    assert seen_caps == [18, 10]
    assert result.evidence_frame == 120
    retry_data = seen_payloads[1]
    assert set(loss_frames) <= set(retry_data['displayed_frame_ids'])
    assert any(row['frame'] == 120 and row['guard_pressed'] for row in retry_data['candidate_phases'])


def test_overflow_budget_keeps_at_least_one_pressed_candidate_and_spreads_discrete_losses():
    # 12 discrete losses + 3 distinct verified pressed candidates cannot all fit in max_frames=10.
    frame_ids = list(range(1, 260))
    loss_frames = [20 + i * 20 for i in range(12)]  # 20, 40, ..., 240
    loss_map = {
        fid: Loss(fid, fid * 50, fid * 50, 1.0, 0.1 if fid == 100 else 0.8)
        for fid in loss_frames
    }
    samples = _samples(frame_ids, losses=loss_map)
    pressed_specs = [(1, 150), (2, 190), (3, 230)]
    forecasts = tuple(Forecast(m, fr, fr * 50, fr * 50 + 150, 0.9, 1.0, True) for m, fr in pressed_specs)
    trials = tuple(
        dict(frame=fr, policy=1, reason='timed_guard', move=m, predicted_ms=fr * 50 + 150,
             control='j', state='finished', presses={'j': 1}, appointment_id=m)
        for m, fr in pressed_specs
    )
    clip = Clip(samples, (), (), trials, forecasts=forecasts)

    payload, ids = _check_invariants(clip, 10)
    assert len(ids) == 10
    assert {1, 259} <= ids
    # At least one verified pressed candidate is guaranteed even when discrete losses overflow budget.
    pressed_shown = [row['frame'] for row in payload['candidate_phases'] if row['guard_pressed']]
    assert len(pressed_shown) >= 1
    # Discrete losses preserve earliest, latest, peak-amount hit (f100), and span early+middle+late.
    shown_losses = sorted(set(loss_frames) & ids)
    assert 20 in shown_losses and 240 in shown_losses and 100 in shown_losses
    assert any(40 <= fid <= 160 and fid != 100 for fid in shown_losses)
    assert any(160 <= fid <= 220 for fid in shown_losses)

    # At cap=18, endpoints (2) + all 12 discrete losses + all 3 pressed candidates = 17 <= 18 all fit!
    payload18, ids18 = _check_invariants(clip, 18)
    assert set(loss_frames) <= ids18
    assert {150, 190, 230} <= {row['frame'] for row in payload18['candidate_phases'] if row['guard_pressed']}


def test_cumulative_declines_and_companion_only_trials_never_crowd_out_real_core_evidence():
    frame_ids = list(range(1, 201))
    discrete_ids = (30, 150)
    cumulative_ids = (50, 60, 70, 80, 90, 100, 110, 120)
    loss_map = {
        **{fid: Loss(fid, fid * 50, fid * 50, 1.0, 0.3) for fid in discrete_ids},
        **{fid: Loss(fid, fid * 50, fid * 50, 1.0, 0.1, decline_from=fid - 5) for fid in cumulative_ids},
    }
    samples = _samples(frame_ids, losses=loss_map)
    forecasts = (
        Forecast(1, 45, 2250, 2450, 0.9, 1.0, True),    # genuine primary press
        Forecast(2, 135, 6750, 6950, 0.9, 1.0, True),   # genuine primary press
        Forecast(3, 175, 8750, 8950, 0.9, 1.0, True),   # companion-only press (NOT primary!)
        Forecast(4, 185, 9250, 9450, 0.9, 1.0, True),   # fallback companion-only press (NOT primary!)
    )
    trials = (
        dict(frame=45, policy=1, reason='timed_guard', move=1, predicted_ms=2450,
             control='j', state='finished', presses={'j': 1}, appointment_id=1),
        dict(frame=135, policy=1, reason='timed_guard', move=2, predicted_ms=6950,
             control='j', guard_controls=['e', 'j'], state='finished', presses={'e': 1}, appointment_id=2),
        dict(frame=175, policy=1, reason='timed_guard', move=3, predicted_ms=8950,
             control='j', companion='q', state='finished', presses={'q': 1}, appointment_id=3),
        dict(frame=185, policy=1, reason='timed_guard', move=4, predicted_ms=9450,
             control='k', companion='e', used_fallback=True, guard_controls=['e', 'j'],
             state='finished', presses={'e': 1}, appointment_id=4),
    )
    clip = Clip(samples, (), (), trials, forecasts=forecasts)

    payload, ids = _check_invariants(clip, 10)
    assert set(discrete_ids) <= ids
    assert {45, 135} <= ids
    pressed_shown = {row['frame'] for row in payload['candidate_phases'] if row['guard_pressed']}
    assert pressed_shown == {45, 135}


def test_unissued_observation_candidates_remain_visible_when_no_guards_pressed():
    frame_ids = list(range(1, 160))
    loss_map = {60: Loss(60, 3000, 3000, 1.0, 0.3), 120: Loss(120, 6000, 6000, 1.0, 0.3)}
    samples = _samples(frame_ids, losses=loss_map)
    forecasts = (
        Forecast(5, 50, 2500, 2700, 0.85, 1.0, False),
        Forecast(6, 110, 5500, 5700, 0.85, 1.0, False),
    )
    opportunities = (
        dict(frame=50, move=5, policy=1, horizon_ms=200, status='scheduled', plan_source='guard',
             control='j', lead_ms=100, appointment_id=1, lifecycle='cancelled', cancel_reason='policy_published'),
        dict(frame=110, move=6, policy=1, horizon_ms=200, status='scheduled', plan_source='guard',
             control='j', lead_ms=100, appointment_id=2, lifecycle='dispatch_rejected', trial_state='busy'),
    )
    bursts = (dict(frame=52, loss_frame=60), dict(frame=112, loss_frame=120))
    clip = Clip(samples, (), (), (), forecasts=forecasts, opportunities=opportunities, bursts=bursts)

    for cap in (10, 14, 18, None):
        payload, ids = _check_invariants(clip, cap)
        assert {50, 60, 110, 120} <= ids
        assert {row['frame'] for row in payload['candidate_phases']} == {50, 110}
        assert all(row['guard_pressed'] is False for row in payload['candidate_phases'])


def test_segment_isolation_unsampled_loss_and_boundary_validation():
    # Segment 0: frames 1..10 (ms 100..1000). Segment 1: frames 50..60 (ms 5000..6000).
    # Loss on f51 (5100ms) has -2100ms context offset (3000ms), which is closer to seg0's 1000ms
    # than Wait: 3000ms is equidistant to 1000 and 5000; test 2900ms (closer to seg0=1000ms than seg1=5000ms)!
    seg0 = list(range(1, 11))
    seg1 = list(range(50, 61))
    segments = {**{f: 0 for f in seg0}, **{f: 1 for f in seg1}}
    ms_map = {**{f: f * 100 for f in seg0}, **{f: 5000 + (f - 50) * 100 for f in seg1}}
    loss_map = {51: Loss(51, 5100, 5100, 1.0, 0.4)}
    samples = _samples(seg0 + seg1, losses=loss_map, segments=segments, ms_map=ms_map)
    # Forecast in seg1 with unsampled peak_frame=999 must not fabricate frame 999.
    forecasts = (Forecast(3, 52, 5200, 5600, 0.9, 1.0, True, peak_frame=999),)
    clip = Clip(samples, (), (), (), forecasts=forecasts)

    selected_full = select_frames(clip)
    selected_ids = {s.frame for s in selected_full}
    # Only seg0's mandatory endpoint (frame 1) should come from seg0; loss context stays in seg1.
    assert selected_ids & set(seg0) == {1}
    assert 999 not in selected_ids and 51 in selected_ids and 52 in selected_ids

    # max_frames=1 returns last frame; invalid caps and empty clip raise ValueError.
    assert [s.frame for s in select_frames(clip, max_frames=1)] == [60]
    with pytest.raises(ValueError):
        select_frames(clip, max_frames=0)
    with pytest.raises(ValueError):
        select_frames(clip, max_frames=False)
    with pytest.raises(ValueError):
        select_frames(Clip((), (), (), ()))


def test_post_loss_transition_survives_irregular_segments_under_18_10_and_retry():
    # Segment 0: early forecast + dense frames; Segment 1: discrete loss at f100 (10000ms);
    # Segments 2..9: sparse irregular interior transition (12000..16500ms);
    # Segments 10..15: dense late cluster (18200..19000ms).
    early = [(f, f * 50, 0) for f in range(1, 51)]
    pre_hit = [(f, 9500 + (f - 90) * 50, 1) for f in range(90, 103)]  # f100 @ 10000ms, f102 @ 10100ms
    mid_transition = [
        (120, 12000, 2), (135, 13400, 3), (150, 14500, 4),
        (165, 15800, 5), (175, 16600, 6),
    ]
    late_cluster = [(190 + i, 18200 + i * 80, 10 + (i // 2)) for i in range(11)]  # f190..f200 @ 18200..19000ms
    spec = early + pre_hit + mid_transition + late_cluster
    fids = [f for f, _, _ in spec]
    ms_map = {f: ms for f, ms, _ in spec}
    segs = {f: seg for f, _, seg in spec}
    samples = _samples(fids, losses={100: Loss(100, 10000, 10000, 1.0, 0.3)}, segments=segs, ms_map=ms_map)
    forecasts = (Forecast(4, 25, 1250, 1500, 0.9, 1.0, False),)
    clip = Clip(samples, (), (), (), forecasts=forecasts)

    mid_ids = {f for f, _, _ in mid_transition}
    for cap in (18, 10, None):
        payload, ids = _check_invariants(clip, cap)
        assert {1, 25, 100, 200} <= ids
        assert ids & mid_ids, f'cap={cap} dropped all interior post-loss transition frames: {sorted(ids)}'
        # Unrelated seg0 frames outside early forecast neighborhood stay isolated from seg1 loss windups.
        assert all(f not in ids for f in range(40, 51))
        # Returned samples keep exact source segments (never conflating distinct segments as one).
        chosen = select_frames(clip, max_frames=cap)
        assert [s.frame for s in chosen] == payload['displayed_frame_ids']
        assert all(s.segment == segs[s.frame] for s in chosen)

    # Real review_episode 18 -> 10 retry path retains interior transition on both attempts.
    seen_ids: list[set[int]] = []

    class CaptureRetry:
        def structured_review(self, name, model, instructions, description, *, images, prompt_text, cancel, constrain, validate):
            seen_ids.append(set(json.loads(prompt_text)['displayed_frame_ids']))
            raise CurlTransportError('retry')

    with pytest.raises(CurlTransportError):
        review_episode(CaptureRetry(), clip, {}, {}, Event())
    assert len(seen_ids) == 2
    assert len(seen_ids[0]) <= 18 and len(seen_ids[1]) <= 10
    assert seen_ids[0] & mid_ids and seen_ids[1] & mid_ids


def test_post_loss_edge_cases_no_interior_short_tail_no_loss_and_pressed_vs_overflow():
    # 1) No interior samples between last loss and clip end -> zero fabrication.
    fids = list(range(1, 21)) + [200]
    ms_map = {f: f * 50 for f in range(1, 21)} | {200: 10000}
    clip_gap = Clip(_samples(fids, losses={20: Loss(20, 1000, 1000, 1.0, 0.3)}, ms_map=ms_map), (), (), ())
    _, ids_gap = _check_invariants(clip_gap, 10)
    assert {1, 20, 200} <= ids_gap and ids_gap <= set(fids)

    # 2) Short dense tail (300ms after loss) keeps interior transition when budget allows without losing core.
    short_fids = list(range(1, 107))
    clip_short = Clip(_samples(short_fids, losses={100: Loss(100, 5000, 5000, 1.0, 0.3)}), (), (), ())
    _, ids_short = _check_invariants(clip_short, 10)
    assert {1, 100, 106} <= ids_short
    assert ids_short & {101, 102, 103, 104, 105}

    # 3) No losses -> preserves standard non-loss timeline spread cleanly.
    clip_noloss = Clip(_samples(list(range(1, 101))), (Edge(2500, 1, 'w', True, 0, 0),), (), ())
    _, ids_noloss = _check_invariants(clip_noloss, 10)
    assert {1, 100} <= ids_noloss and any(30 <= f <= 70 for f in ids_noloss)

    # 4) Pressed + unissued candidates + 2 discrete losses + long tail fit together in cap=10.
    long_fids = list(range(1, 261))  # 50..13000ms
    losses = {40: Loss(40, 2000, 2000, 1.0, 0.25), 80: Loss(80, 4000, 4000, 1.0, 0.35)}
    forecasts = (
        Forecast(1, 35, 1750, 1950, 0.9, 1.0, True),
        Forecast(2, 75, 3750, 3950, 0.85, 1.0, False),
    )
    trials = (
        dict(frame=35, policy=1, reason='timed_guard', move=1, predicted_ms=1950,
             control='j', state='finished', presses={'j': 1}, appointment_id=1),
    )
    clip_mix = Clip(_samples(long_fids, losses=losses), (), (), trials, forecasts=forecasts)
    payload_mix, ids_mix = _check_invariants(clip_mix, 10)
    assert {1, 35, 40, 75, 80, 260} <= ids_mix
    assert any(130 <= f <= 210 for f in ids_mix)  # real mid-transition frame preserved alongside core evidence
    assert [r['frame'] for r in payload_mix['candidate_phases'] if r['guard_pressed']] == [35]

    # 5) Over-budget (10 discrete losses + 2 pressed candidates + long tail under cap=10):
    #    core Tier 0/1 evidence (endpoints + pressed + discrete losses) is NEVER crowded out by tail transition.
    many_losses = {10 + i * 10: Loss(10 + i * 10, (10 + i * 10) * 50, (10 + i * 10) * 50, 1.0, 0.3) for i in range(10)}
    fcs_ov = (Forecast(1, 25, 1250, 1450, 0.9, 1.0, True), Forecast(2, 55, 2750, 2950, 0.9, 1.0, True))
    tr_ov = tuple(
        dict(frame=f.frame, policy=1, reason='timed_guard', move=f.move, predicted_ms=f.contact_ms,
             control='j', state='finished', presses={'j': 1}, appointment_id=f.move)
        for f in fcs_ov
    )
    clip_ov = Clip(_samples(list(range(1, 301)), losses=many_losses), (), (), tr_ov, forecasts=fcs_ov)
    payload_ov, ids_ov = _check_invariants(clip_ov, 10)
    assert len(ids_ov) == 10 and {1, 300} <= ids_ov
    assert any(r['guard_pressed'] for r in payload_ov['candidate_phases'])
    assert len(ids_ov & set(many_losses)) == 7  # 2 endpoints + 1 guaranteed pressed + 7 discrete losses = 10
