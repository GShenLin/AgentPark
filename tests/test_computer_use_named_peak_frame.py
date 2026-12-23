"""Offline regressions for preserving NamedView peak_frame through MoveClock, trace, and review."""
from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np

from src.computer_use.fast_actor.learning import review
from src.computer_use.fast_actor.learning.frame_trace import EpisodeFrameTraceRecorder
from src.computer_use.fast_actor.learning.recording_types import Clip, Sample, SceneState
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.move_clock import Move, MoveClock, Prefix
from src.computer_use.realtime.phase_match import NamedView, Study, View
from src.computer_use.realtime.prefix_match import feature, sequence
from src.computer_use.realtime.replay_kernel import propose_timing
from src.computer_use.realtime.subject_tracks import Subject
from src.computer_use.realtime.trajectory import Motion


def _make_samples(count: int = 31, *, present_through: int = 6, seed: int = 18, subject_id: int = 7) -> tuple[Sample, ...]:
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(count):
        views = rng.integers(0, 220, (2, 10, 10), dtype=np.uint8)
        person = Subject(subject_id, 0.42, 0.5, i * 40, 0.42, 0.05, 1.0, 'sustained', views.tobytes())
        pixels = np.full((120, 160, 3), min(255, i * 6), np.uint8)
        ok, jpg = cv2.imencode('.jpg', pixels)
        assert ok
        rows.append(
            Sample(
                100 + i * 3,
                i * 40,
                1,
                jpg.tobytes(),
                None,
                None,
                Motion(),
                1,
                subjects=(person,) if i <= present_through else (),
            )
        )
    return tuple(rows)


def test_named_view_retains_actual_peak_frame_for_trace_review_and_pruned_clip(tmp_path: Path):
    rows = _make_samples(31, present_through=6)
    peak_row = rows[6]
    assert peak_row.frame == 118 and rows[7].frame == 121
    template = NamedView(
        subject=23,
        anchor=999,
        lead_ms=360,
        span_ms=240,
        poses=b''.join(rows[i].subjects[0].views for i in (0, 3, 6)).hex(),
        threshold=0.85,
        margin=0.3,
        source='offline_named_view',
    )
    clock = MoveClock([Move(number=1, name='arc', prefixes=[], views=[template])])
    hits = []
    rec = EpisodeFrameTraceRecorder(tmp_path / 'trace', max_bytes=0)
    try:
        for row in rows:
            hit = clock.observe(row.frame, row.ms, row.segment, row.decode(), row.subjects)
            if row.frame == peak_row.frame:
                assert clock.peaks[1].frame == 118 and clock.peaks[1].peak_frame == 118
            if hit:
                hits.append(hit)
            assert rec.enqueue_sample(SceneState(row, {}, (), hit))
    finally:
        stats = rec.close()
    assert stats['status'] == 'closed' and stats['counts']['frames_written'] == len(rows)

    f, = hits
    assert f.frame == 121 and f.ms == 280
    assert f.peak_frame == 118
    assert f.subject == 7 and f.contact_ms == 600 and not f.validated
    assert f.mirrored is False and f.scales == (0, 0)
    assert f.region is None and f.aligned_subject is None and f.motion_support is None and f.impact_key is None
    assert clock.cooldown[1] == 600

    trace = {v['frame']: v for v in (json.loads(line) for line in (rec.dir / 'frames.jsonl').read_bytes().splitlines())}
    assert trace[118]['subjects'][0][0] == 7 and trace[121]['subjects'] == []
    assert trace[121]['forecast']['peak_frame'] == 118
    assert trace[121]['forecast']['frame'] == 121

    # Full clip: review selects the actual peak frame 118 and includes subject 7's track on that frame.
    clip = Clip(rows, (), (), (), forecasts=(f,))
    images, payload, ids = review.timeline(clip)
    phase, = payload['candidate_phases']
    assert phase['source'] == 'track' and phase['frame'] == 121 and phase['matching_frame'] == 118
    assert 118 in ids and 121 in ids
    assert any(frame == 118 and tracks[0][0] == 7 for frame, tracks in payload['subject_tracks'])
    assert len(images) == len(ids)

    # Pruned clip without frame 118's image: review must not fabricate frame 118 or expand referencable images.
    pruned_rows = tuple(row for row in rows if row.frame != 118)
    pruned_allowed = {row.frame for row in pruned_rows}
    pruned_images, pruned_payload, pruned_ids = review.timeline(Clip(pruned_rows, (), (), (), forecasts=(f,)))
    pruned_phase, = pruned_payload['candidate_phases']
    assert pruned_phase['matching_frame'] == 118
    assert 118 not in pruned_ids and set(pruned_ids).issubset(pruned_allowed)
    assert len(pruned_images) == len(pruned_ids)


def test_named_view_updates_peak_frame_when_higher_score_arrives_before_confirmation():
    rng = np.random.default_rng(77)
    base_views = [rng.integers(20, 220, (2, 10, 10), dtype=np.uint8) for _ in range(8)]
    # Frame index 6 (F118) is the exact template; frame index 5 (F115) is a slightly noisier pre-peak.
    v_peak = base_views[6]
    v_pre = np.clip(v_peak.astype(np.int16) + rng.integers(-28, 29, v_peak.shape), 0, 255).astype(np.uint8)
    base_views[5] = v_pre
    # Align triplet indices so index 5 uses (0, 2/3, 5) and index 6 uses (0, 3, 6):
    # Reuse base_views[3] at index 2 so span=200 at i=5 closely matches template pose 1, while i=6 is exact 1.0!
    base_views[2] = base_views[3].copy()

    rows = []
    for i in range(9):
        person = Subject(7, 0.42, 0.5, i * 40, 0.42, 0.05, 1.0, 'sustained', base_views[i].tobytes()) if i <= 6 else None
        pixels = np.full((120, 160, 3), i * 8, np.uint8)
        ok, jpg = cv2.imencode('.jpg', pixels)
        assert ok
        rows.append(
            Sample(
                100 + i * 3,
                i * 40,
                1,
                jpg.tobytes(),
                None,
                None,
                Motion(),
                1,
                subjects=(person,) if person is not None else (),
            )
        )

    template = NamedView(
        subject=9,
        anchor=555,
        lead_ms=360,
        span_ms=240,
        poses=b''.join(base_views[i].tobytes() for i in (0, 3, 6)).hex(),
        threshold=0.70,
        margin=0.2,
        source='rising_peak_named_view',
    )
    clock = MoveClock([Move(number=1, name='arc', prefixes=[], views=[template])])
    hits = []
    saw_pre_peak = False
    for row in rows:
        hit = clock.observe(row.frame, row.ms, row.segment, row.decode(), row.subjects)
        if row.frame == 115:
            assert 1 in clock.peaks and clock.peaks[1].peak_frame == 115
            pre_score = clock.peaks[1].score
            saw_pre_peak = True
        if row.frame == 118:
            assert saw_pre_peak
            assert 1 in clock.peaks and clock.peaks[1].peak_frame == 118
            assert clock.peaks[1].score > pre_score
        if hit:
            hits.append(hit)

    f, = hits
    assert f.frame == 121 and f.ms == 280
    assert f.peak_frame == 118
    assert f.contact_ms == 240 + 360


def test_named_view_segment_change_and_time_gap_reset_without_leaking_peak():
    rows = _make_samples(10, present_through=6)
    template = NamedView(
        subject=23,
        anchor=999,
        lead_ms=360,
        span_ms=240,
        poses=b''.join(rows[i].subjects[0].views for i in (0, 3, 6)).hex(),
        threshold=0.85,
        margin=0.3,
        source='segment_reset_view',
    )
    for break_kind in ('segment', 'gap'):
        clock = MoveClock([Move(number=1, name='arc', prefixes=[], views=[template])])
        for row in rows[:7]:
            assert clock.observe(row.frame, row.ms, row.segment, row.decode(), row.subjects) is None
        assert clock.peaks[1].peak_frame == 118
        nxt = rows[7]
        seg = 2 if break_kind == 'segment' else nxt.segment
        ms = nxt.ms + 150 if break_kind == 'gap' else nxt.ms
        assert clock.observe(nxt.frame, ms, seg, nxt.decode(), ()) is None
        assert clock.peaks == {}
        assert 1 not in clock.cooldown


def test_named_impact_and_prefix_branches_keep_distinct_fields_and_competition():
    rows = _make_samples(10, present_through=6, seed=31)
    poses_hex = b''.join(rows[i].subjects[0].views for i in (0, 3, 6)).hex()
    named_view = NamedView(
        subject=23, anchor=999, lead_ms=360, span_ms=240, poses=poses_hex,
        threshold=0.85, margin=0.3, source='named_branch', verified=True,
    )
    named_move = Move(
        number=1, name='named', prefixes=[], views=[named_view], residuals=[10], recent_outcomes=[True],
    )
    # Competing unvalidated NamedView on the same pose must lose to validated move 1 cleanly.
    shadow_view = NamedView(
        subject=23, anchor=888, lead_ms=360, span_ms=240, poses=poses_hex,
        threshold=0.85, margin=0.3, source='shadow_branch', verified=False,
    )
    shadow_move = Move(number=2, name='shadow', prefixes=[], views=[shadow_view])

    clock_named = MoveClock([named_move, shadow_move])
    hits_named = [
        h for row in rows
        if (h := clock_named.observe(row.frame, row.ms, row.segment, row.decode(), row.subjects)) is not None
    ]
    fn, = hits_named
    assert fn.move == 1 and fn.validated is True and fn.frame == 121 and fn.peak_frame == 118
    assert fn.subject == 7 and fn.impact_key is None and fn.contact_ms == 610
    assert fn.region is None and fn.aligned_subject is None and fn.motion_support is None

    # Impact branch preserves impact_key + subject + peak_frame without appearance fields.
    ev = ImpactEvidence(
        key='a' * 32,
        response=ResponseWindow(control='x', companion=None, hold_ms=160, earliest_ms=220, latest_ms=60),
        before=0.9, after=0.7, reaction_ms=20, press_lead_ms=100,
    )
    view = View(subject=23, anchor=777, lead_ms=360, span_ms=240, poses=poses_hex, threshold=0.85, margin=0.3)
    timing = TimingProposal.model_validate(propose_timing(ev.model_dump(), [view.model_dump()]))
    study = Study(frame=800, at_ms=9000, tested=5, passes=5, candidates=[view], timing=timing)
    clock_impact = MoveClock([])
    hits_impact = [
        h for row in rows
        if (h := clock_impact.observe(row.frame, row.ms, row.segment, row.decode(), row.subjects, (study,))) is not None
    ]
    fi, = hits_impact
    assert fi.move is None and fi.impact_key == 'a' * 32 and fi.frame == 121 and fi.peak_frame == 118
    assert fi.subject == 7 and fi.region is None and fi.aligned_subject is None and fi.motion_support is None

    # Appearance prefix branch preserves region + motion_support + peak_frame without track subject/scales.
    rng = np.random.default_rng(55)
    base = rng.integers(30, 210, (112, 192, 3), dtype=np.uint8)
    bgrs = [base.copy() for _ in range(7)]
    for i in range(6):
        bgrs[i][20:92, 40:152] = rng.integers(10, 245, (72, 112, 3), dtype=np.uint8)
    hist = [(i * 60, feature(bgrs[i])) for i in range(5)]
    seq = sequence(hist, 1.0)
    assert seq is not None
    crop = seq[4:22, 10:34].copy()
    pfx = Prefix(source='pfx_branch', width=24, height=18, lead_ms=360, threshold=0.5, features=crop.tobytes().hex())
    clock_pfx = MoveClock([Move(number=3, name='pfx', prefixes=[pfx])])
    hits_pfx = [
        h for i, bgr in enumerate(bgrs)
        if (h := clock_pfx.observe(200 + i * 3, i * 60, 1, bgr, ())) is not None
    ]
    fp, = hits_pfx
    assert fp.move == 3 and fp.frame == 215 and fp.peak_frame == 212
    assert fp.subject is None and fp.mirrored is False and fp.scales is None and fp.impact_key is None
    assert fp.region is not None and fp.motion_support is not None and fp.motion_support >= 0.99
