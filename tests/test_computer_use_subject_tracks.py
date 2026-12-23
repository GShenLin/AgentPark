"""Portable synthetic tests for candidate-prioritized bounded subject_tracks summaries."""
from __future__ import annotations

from dataclasses import replace

import pytest

from src.computer_use.fast_actor.learning.recording_types import Clip, Edge, Sample
from src.computer_use.fast_actor.learning.review import timeline
from src.computer_use.fast_actor.learning.subject_tracks import MAX_FRAME_SUBJECT_TRACKS, summarize_subject_tracks
from src.computer_use.fast_actor.learning.teaching_evidence import build_teaching_timeline
from src.computer_use.realtime.move_clock import Forecast
from src.computer_use.realtime.subject_tracks import Subject
from src.computer_use.realtime.trajectory import Motion


def _subj(number: int, ms: int) -> Subject:
    return Subject(number, 0.1 + 0.03 * (number % 10), 0.25, ms, 0.2, 0.1, 1.0, 'sustained', b'')


def _make_clip(*, peak_subjects: tuple[Subject, ...], confirm_subjects: tuple[Subject, ...] = (),
               forecasts: tuple[Forecast, ...] = (), inputs: tuple[Edge, ...] = (),
               segments: dict[int, int] | None = None) -> Clip:
    segments = segments or {}
    frame_ids = [100 + i * 3 for i in range(31)]  # 100, 103, ..., 190 (includes 118 and 121)
    samples = []
    for idx, fid in enumerate(frame_ids):
        ms = idx * 40
        if fid == 118:
            subjs = peak_subjects
        elif fid == 121:
            subjs = confirm_subjects
        else:
            subjs = (_subj(50, ms), _subj(51, ms))
        samples.append(Sample(fid, ms, 1, b'jpg', 0.8, None, Motion(), segments.get(fid, 0), subjects=subjs))
    return Clip(tuple(samples), inputs, (), (), forecasts=forecasts)


@pytest.mark.parametrize('kind', ['track', 'impact'])
@pytest.mark.parametrize('rank,count,expected_ids', [
    (1, 1, [7]),
    (1, 5, [7, 50, 51, 52]),
    (4, 5, [50, 51, 52, 7]),
    (5, 5, [50, 51, 52, 7]),
    (7, 9, [50, 51, 52, 7]),
    (10, 12, [50, 51, 52, 7]),
    (12, 12, [50, 51, 52, 7]),
])
def test_timeline_retains_nominated_track_and_impact_subject_without_changing_images(kind, rank, count, expected_ids):
    others = tuple(_subj(50 + j, 240) for j in range(count - 1))
    peak_subjs = others[:rank - 1] + (_subj(7, 240),) + others[rank - 1:]
    if kind == 'track':
        fc = Forecast(1, 121, 280, 600, 0.95, 1.0, True, subject=7, peak_frame=118)
    else:
        fc = Forecast(None, 121, 280, 600, 0.95, 1.0, False, subject=7, peak_frame=118, impact_key='a' * 32)
    clip = _make_clip(peak_subjects=peak_subjs, confirm_subjects=(_subj(50, 280),), forecasts=(fc,))

    # Reference clip with rank=1 must yield the exact same selected frames across every cap.
    ref_subjs = (_subj(7, 240),) + others
    ref_clip = replace(clip, samples=tuple(replace(s, subjects=ref_subjs) if s.frame == 118 else s for s in clip.samples))

    for cap in (None, 18, 10):
        imgs, payload, ids = timeline(clip, max_frames=cap)
        _, ref_payload, ref_ids = timeline(ref_clip, max_frames=cap)
        assert ids == ref_ids and payload['displayed_frame_ids'] == ref_payload['displayed_frame_ids']
        assert len(imgs) == len(ids) and 118 in ids and 121 in ids
        phase, = payload['candidate_phases']
        assert phase['source'] == kind and phase['subject'] == 7 and phase['matching_frame'] == 118
        tracks = dict(payload['subject_tracks'])
        shown_peak = [row[0] for row in tracks[118]]
        assert shown_peak == expected_ids
        assert len(shown_peak) == len(set(shown_peak)) <= MAX_FRAME_SUBJECT_TRACKS
        # Subject 7 is absent on confirmation frame 121 and must never be copied there.
        assert 7 not in [row[0] for row in tracks.get(121, [])]


def test_appearance_aligned_subject_never_impersonates_track_subject():
    peak_subjs = tuple(_subj(sid, 240) for sid in (50, 51, 52, 53, 7))
    fc = Forecast(1, 121, 280, 600, 0.9, 1.0, True, subject=None, peak_frame=118, aligned_subject=7)
    clip = _make_clip(peak_subjects=peak_subjs, forecasts=(fc,))
    for cap in (None, 18, 10):
        _, payload, ids = timeline(clip, max_frames=cap)
        assert 118 in ids and 121 in ids
        phase, = payload['candidate_phases']
        assert phase['source'] == 'appearance' and phase['subject'] is None
        tracks = dict(payload['subject_tracks'])
        assert [row[0] for row in tracks[118]] == [50, 51, 52, 53]


def test_negative_cases_missing_frames_cross_segment_no_subject_and_unassociated():
    peak_subjs = tuple(_subj(sid, 240) for sid in (50, 51, 52, 53, 7))

    # 1) Unassociated displayed frame (no candidates): original first 4 preserved.
    clip_none = _make_clip(peak_subjects=peak_subjs)
    clip_none = replace(
        clip_none,
        samples=tuple(replace(s, subjects=peak_subjs) if s.frame == 100 else s for s in clip_none.samples),
    )
    _, payload_none, ids_none = timeline(clip_none)
    assert 100 in ids_none
    assert [row[0] for row in dict(payload_none['subject_tracks'])[100]] == [50, 51, 52, 53]

    # 2) Candidate with peak_frame=None: original first 4 preserved on displayed confirmation frame.
    fc_nopeak = Forecast(1, 121, 280, 600, 0.9, 1.0, True, subject=7, peak_frame=None)
    _, payload_nopeak, ids_nopeak = timeline(_make_clip(peak_subjects=(), confirm_subjects=peak_subjs, forecasts=(fc_nopeak,)))
    assert 121 in ids_nopeak
    assert [row[0] for row in dict(payload_nopeak['subject_tracks'])[121]] == [50, 51, 52, 53]

    # 3) Nominated subject absent on matching frame (even if present on confirmation frame 121): never borrowed.
    fc_absent = Forecast(1, 121, 280, 600, 0.9, 1.0, True, subject=99, peak_frame=118)
    _, payload_absent, _ = timeline(_make_clip(
        peak_subjects=peak_subjs, confirm_subjects=(_subj(99, 280),), forecasts=(fc_absent,),
    ))
    assert [row[0] for row in dict(payload_absent['subject_tracks'])[118]] == [50, 51, 52, 53]

    # 4) Matching frame pruned (clip.after(118)): 118 never fabricated, 7 never added to 121.
    fc_valid = Forecast(1, 121, 280, 600, 0.9, 1.0, True, subject=7, peak_frame=118)
    pruned = _make_clip(peak_subjects=peak_subjs, confirm_subjects=(_subj(50, 280),), forecasts=(fc_valid,)).after(118)
    _, payload_pruned, kept = timeline(pruned)
    assert 118 not in kept and 118 not in dict(payload_pruned['subject_tracks'])
    assert 7 not in [row[0] for row in dict(payload_pruned['subject_tracks']).get(121, [])]

    # 5) Confirmation frame not displayed -> must NOT nominate subject on matching frame 118.
    s118 = Sample(118, 240, 1, b'', 0.8, None, Motion(), 0, subjects=peak_subjs)
    rows_no_confirm = summarize_subject_tracks(
        [s118],
        [dict(frame=121, matching_frame=118, subject=7, source='track')],
    )
    assert [row[0] for row in dict(rows_no_confirm)[118]] == [50, 51, 52, 53]

    # 6) Cross-segment candidate (confirm in seg 1, matching_frame in seg 0) -> never pulls cross-segment subject.
    s121_seg1 = Sample(121, 280, 1, b'', 0.8, None, Motion(), 1, subjects=())
    rows_cross = summarize_subject_tracks(
        [s118, s121_seg1],
        [dict(frame=121, matching_frame=118, subject=7, source='track')],
    )
    assert [row[0] for row in dict(rows_cross)[118]] == [50, 51, 52, 53]

    # 7) Matching frame with empty subjects -> omitted cleanly (never fabricated).
    s118_empty = Sample(118, 240, 1, b'', 0.8, None, Motion(), 0, subjects=())
    s121_same = Sample(121, 280, 1, b'', 0.8, None, Motion(), 0, subjects=(_subj(7, 280),))
    rows_empty = summarize_subject_tracks(
        [s118_empty, s121_same],
        [dict(frame=121, matching_frame=118, subject=7, source='track')],
    )
    assert 118 not in dict(rows_empty)


def test_multiple_candidates_and_duplicate_subjects_on_same_matching_frame():
    s118 = Sample(
        118, 240, 1, b'', 0.8, None, Motion(), 0,
        subjects=tuple(_subj(sid, 240) for sid in (50, 51, 52, 53, 7, 8, 9, 10, 11)),
    )
    s121 = Sample(121, 280, 1, b'', 0.8, None, Motion(), 0, subjects=())

    # Duplicate nominations for subject 7 -> deduplicated once.
    dup_rows = summarize_subject_tracks(
        [s118, s121],
        [
            dict(frame=121, matching_frame=118, subject=7, source='track'),
            dict(frame=121, matching_frame=118, subject=7, source='impact'),
        ],
    )
    assert [row[0] for row in dict(dup_rows)[118]] == [50, 51, 52, 7]

    # Head-resident nominated subject 53 (4th slot) is protected when swapping in 7 -> evicts 52, keeps order.
    protect_rows = summarize_subject_tracks(
        [s118, s121],
        [
            dict(frame=121, matching_frame=118, subject=53, source='track'),
            dict(frame=121, matching_frame=118, subject=7, source='track'),
        ],
    )
    assert [row[0] for row in dict(protect_rows)[118]] == [50, 51, 53, 7]

    # Two outside nominations (7, 8) -> evicts trailing 53, 52; preserves remaining order.
    two_rows = summarize_subject_tracks(
        [s118, s121],
        [
            dict(frame=121, matching_frame=118, subject=7, source='track'),
            dict(frame=121, matching_frame=118, subject=8, source='impact'),
        ],
    )
    assert [row[0] for row in dict(two_rows)[118]] == [50, 51, 7, 8]

    # More than 4 distinct nominations on one frame -> capped cleanly at 4 in candidate order.
    five_rows = summarize_subject_tracks(
        [s118, s121],
        [dict(frame=121, matching_frame=118, subject=sid, source='track') for sid in (7, 8, 9, 10, 11)],
    )
    assert [row[0] for row in dict(five_rows)[118]] == [7, 8, 9, 10]


def test_teaching_timeline_rebuild_preserves_nominated_peak_subject_when_adding_brackets():
    peak_subjs = tuple(_subj(sid, 240) for sid in (50, 51, 52, 53, 7))
    fc = Forecast(1, 121, 280, 600, 0.95, 1.0, True, subject=7, peak_frame=118)
    edges = (
        Edge(15, 1, 'f', True, 0, 0), Edge(25, 1, 'f', False, 0, 0),
        Edge(55, 1, 'g', True, 0, 0), Edge(65, 1, 'g', False, 0, 0),
        Edge(810, 1, 'g', True, 0, 0), Edge(820, 1, 'g', False, 0, 0),
        Edge(910, 1, 'g', True, 0, 0), Edge(920, 1, 'g', False, 0, 0),
    )
    clip = _make_clip(peak_subjects=peak_subjs, forecasts=(fc,), inputs=edges)

    _, base_payload, base_ids = timeline(clip, controls={'f', 'g'})
    _, teach_payload, teach_ids = build_teaching_timeline(
        clip, controls={'f', 'g'}, tracked_controls={'f'},
    )
    assert 118 in base_ids and 121 in base_ids
    assert teach_ids > base_ids and 103 in (teach_ids - base_ids)
    assert teach_payload['candidate_phases'] == base_payload['candidate_phases']
    assert [row[0] for row in dict(base_payload['subject_tracks'])[118]] == [50, 51, 52, 7]
    assert [row[0] for row in dict(teach_payload['subject_tracks'])[118]] == [50, 51, 52, 7]


def test_duplicate_raw_subjects_deduplicate_stably_only_when_swap_is_needed():
    pool = {sid: _subj(sid, 240) for sid in (50, 51, 52, 53, 7, 8)}
    s121 = Sample(121, 280, 1, b'', 0.8, None, Motion(), 0, subjects=())
    s124 = Sample(124, 320, 1, b'', 0.8, None, Motion(), 0, subjects=())

    def run(raw_ids, phases):
        s118 = Sample(118, 240, 1, b'', 0.8, None, Motion(), 0, subjects=tuple(pool[n] for n in raw_ids))
        rows = summarize_subject_tracks([s118, s121, s124], phases)
        return [row[0] for row in dict(rows)[118]]

    # 1) Single outside candidate with duplicate head entry -> matches deduplicated input [50, 51, 52, 7].
    assert run((50, 50, 51, 52, 7), [dict(frame=121, matching_frame=118, subject=7, source='track')]) == [50, 51, 52, 7]

    # 2) Four protected candidates with duplicate 50 -> each protected ID occupies one slot, 7 retained.
    four_phases = [dict(frame=121, matching_frame=118, subject=n, source='track') for n in (50, 51, 52, 7)]
    assert run((50, 50, 51, 52, 7), four_phases) == [50, 51, 52, 7]

    # 3) Four identical 50s + 7 with two separate confirmation frames F124/F121 -> [50, 7].
    two_confirms = [
        dict(frame=124, matching_frame=118, subject=50, source='track'),
        dict(frame=121, matching_frame=118, subject=7, source='track'),
    ]
    assert run((50, 50, 50, 50, 7), two_confirms) == [50, 7]

    # 4) Still > 4 unique tracks after dedup -> evicts trailing non-protected in clean order.
    assert run((50, 50, 51, 52, 53, 7), [dict(frame=121, matching_frame=118, subject=7, source='track')]) == [50, 51, 52, 7]
    assert run((50, 50, 51, 52, 53, 7), [
        dict(frame=121, matching_frame=118, subject=53, source='track'),
        dict(frame=121, matching_frame=118, subject=7, source='track'),
    ]) == [50, 51, 53, 7]

    # 5) Earliest real summary wins when two distinct Subject instances share the same local track ID.
    first_50 = Subject(50, 0.15, 0.25, 240, 0.2, 0.1, 1.0, 'sustained', b'')
    later_50 = Subject(50, 0.85, 0.75, 240, 0.2, 0.1, 1.0, 'sustained', b'')
    s118_distinct = Sample(118, 240, 1, b'', 0.8, None, Motion(), 0,
                           subjects=(first_50, later_50, pool[51], pool[52], pool[7]))
    rows_distinct = summarize_subject_tracks(
        [s118_distinct, s121],
        [dict(frame=121, matching_frame=118, subject=7, source='track')],
    )
    assert dict(rows_distinct)[118] == [first_50.summary(), pool[51].summary(), pool[52].summary(), pool[7].summary()]

    # 6) Negative controls (no swap needed): original head order/copies remain untouched.
    assert run((50, 50, 51, 52, 7), [
        dict(frame=121, matching_frame=118, subject=50, source='track'),
        dict(frame=121, matching_frame=118, subject=51, source='track'),
    ]) == [50, 50, 51, 52]
    assert run((50, 50, 51, 52, 7), [dict(frame=121, matching_frame=118, subject=99, source='track')]) == [50, 50, 51, 52]
    assert run((50, 50, 51, 52, 7), []) == [50, 50, 51, 52]
    assert run((50, 50, 7), [dict(frame=121, matching_frame=118, subject=7, source='track')]) == [50, 50, 7]


@pytest.mark.parametrize('raw_ids,targets,pressed,needs_swap', [
    ((50, 51, 52, 53, 7), (7, 7), False, True),
    ((50, 51, 52, 53, 7, 7), (7, 7), False, True),
    ((50, 50, 51, 52, 7), (7,), False, True),
    ((50, 50, 51, 52, 7), (50, 51, 52, 7), True, True),
    ((50, 50, 50, 50, 7), (50, 7), False, True),
    ((50, 50, 51, 52, 7), (50, 51), False, False),
    ((50, 50, 51, 52, 7), (99,), False, False),
])
def test_duplicate_raw_subjects_match_clean_control_across_review_and_teaching(raw_ids, targets, pressed, needs_swap):
    pool = {sid: _subj(sid, 240) for sid in (50, 51, 52, 53, 7)}
    edges = (
        Edge(15, 1, 'f', True, 0, 0), Edge(25, 1, 'f', False, 0, 0),
        Edge(55, 1, 'g', True, 0, 0), Edge(65, 1, 'g', False, 0, 0),
        Edge(810, 1, 'g', True, 0, 0), Edge(820, 1, 'g', False, 0, 0),
        Edge(910, 1, 'g', True, 0, 0), Edge(920, 1, 'g', False, 0, 0),
    )

    def make(ids):
        fcs = tuple(
            Forecast(
                i + 1,
                121 if pressed or len(targets) == 1 else 124 - 3 * i,
                280 if pressed or len(targets) == 1 else 320 - 40 * i,
                600, 0.95, 1.0, True, subject=n, peak_frame=118,
            )
            for i, n in enumerate(targets)
        )
        trials = tuple(
            dict(reason='timed_guard', frame=f.frame, move=f.move, predicted_ms=f.contact_ms,
                 control='g', presses={'g': 1})
            for f in fcs
        ) if pressed else ()
        clip = _make_clip(peak_subjects=tuple(pool[n] for n in ids), forecasts=fcs, inputs=edges)
        return replace(clip, trials=trials)

    raw_clip = make(raw_ids)
    clean_clip = make(tuple(dict.fromkeys(raw_ids)))

    for budget in (None, 18, 14, 10, 'teach'):
        if budget == 'teach':
            imgs, body, shown = build_teaching_timeline(raw_clip, controls={'f', 'g'}, tracked_controls={'f'})
            r_imgs, r_body, r_shown = build_teaching_timeline(clean_clip, controls={'f', 'g'}, tracked_controls={'f'})
        else:
            imgs, body, shown = timeline(raw_clip, max_frames=budget)
            r_imgs, r_body, r_shown = timeline(clean_clip, max_frames=budget)
        assert imgs == r_imgs and shown == r_shown and 118 in shown
        assert {k: v for k, v in body.items() if k != 'subject_tracks'} == {
            k: v for k, v in r_body.items() if k != 'subject_tracks'
        }
        seen = [row[0] for row in dict(body['subject_tracks'])[118]]
        ref = [row[0] for row in dict(r_body['subject_tracks'])[118]]
        if needs_swap:
            assert seen == ref
            assert len(seen) == len(set(seen)) <= MAX_FRAME_SUBJECT_TRACKS
            assert {n for n in targets if n in raw_ids} <= set(seen)
        else:
            assert seen == list(raw_ids[:MAX_FRAME_SUBJECT_TRACKS])

