"""Positive and negative regressions for teaching timeline alignment, transfer idle, continued, held_before, and camera."""
from __future__ import annotations

from src.computer_use.fast_actor.learning.frame_input_evidence import format_frame_input_label, frame_input_states
from src.computer_use.fast_actor.learning.recording_types import Clip, Edge, Sample
from src.computer_use.fast_actor.learning.teaching_evidence import build_teaching_timeline
from src.computer_use.realtime.trajectory import Motion


def _sample(frame: int, ms: int, *, policy: int = 1, segment: int = 1) -> Sample:
    return Sample(frame, ms, policy, b'\xff\xd8\xff\xd9', 1.0, None, Motion(), segment)


def _edge(ms: int, key: str, down: bool, *, policy: int = 1,
          transferred: bool = False, dx: int = 0, dy: int = 0) -> Edge:
    return Edge(ms, policy, key, down, dx, dy, transferred=transferred, origin='keys')


def test_build_teaching_timeline_aligns_extra_frames_labels_tail_filter_and_held_before():
    samples = tuple(_sample(i, i * 100) for i in range(51))
    # Includes an out-of-bounds trailing edge (>5000ms) that build_teaching_timeline must filter out.
    edges = (
        _edge(150, 'f', True), _edge(165, 'f', False),
        _edge(400, 'move_relative', False, dx=90),
        _edge(5200, 'f', True),
    )
    clip = Clip(samples, edges, (), ())
    images, payload, shown = build_teaching_timeline(
        clip, controls={'f', 'move_relative'}, tracked_controls={'f'},
    )

    ids = payload['displayed_frame_ids']
    fi = payload['frame_inputs']
    assert len(images) == len(ids) == len(fi) == len(payload['displayed_frames']) == len(shown)
    assert [row['frame'] for row in fi] == ids
    assert [row[0] for row in payload['displayed_frames']] == ids
    assert {1, 2} <= set(ids)
    for img, row in zip(images, fi):
        assert f"Frame {row['frame']}, {row['ms']} ms" in img[0]
        assert format_frame_input_label(row) in img[0]
    assert all(w['down'] <= 5000 and (w['up'] is None or w['up'] <= 5000) for w in payload['inputs'])
    assert payload['verifiable_inputs'] == [dict(source='actor', control='f', press_ms=150, release_ms=165, before=1, after=2)]

    # Frame 1 (100ms) precedes f@150; Frame 2 (200ms) follows f@165; Frame 4 (400ms) has exact camera impulse.
    by_f = {row['frame']: row for row in fi}
    assert by_f[1]['status'] == 'released' and by_f[1]['next_press'] == 'f' and by_f[1]['next_press_ms'] == 150
    assert by_f[2]['status'] == 'released' and by_f[2]['last_release_ms'] == 165 and by_f[2]['idle_ms'] == 35
    if 4 in by_f:
        assert by_f[4]['camera_pan'] is True and by_f[4]['held'] == []

    # held_before with zero in-clip edges for 'w' MUST NOT claim released or no_prior_press.
    hb_images, hb_payload, _ = build_teaching_timeline(
        Clip(samples[:10], (), (), ()),
        controls={'w', 'f'}, tracked_controls={'f'}, held_before=frozenset({'w'}),
    )
    assert hb_payload['held_at_clip_start'] == ['w']
    for img, row in zip(hb_images, hb_payload['frame_inputs']):
        assert row['status'] == 'unknown'
        assert row['held'] == []
        assert row['uncertain'] == {'w': ['missing_down', 'missing_up']}
        assert 'no_prior_press' not in img[0]
        assert 'actor_keys=released' not in img[0]

    # held_before with in-clip release at 300ms: unknown before/at 300, cleanly released after 300.
    rel_rows = {
        r['frame']: r
        for r in frame_input_states(
            Clip(samples[:6], (_edge(300, 'w', False),), (), ()),
            samples[:6],
            held_before=frozenset({'w'}),
        )
    }
    assert rel_rows[2]['status'] == 'unknown' and rel_rows[2]['uncertain'] == {'w': ['missing_down']}
    assert rel_rows[3]['status'] == 'unknown' and set(rel_rows[3]['uncertain']['w']) == {'missing_down', 'same_ms_edge'}
    assert rel_rows[4]['status'] == 'released' and rel_rows[4]['last_release_ms'] == 300 and rel_rows[4]['idle_ms'] == 100

    # held_before with in-clip press@200 without prior release: duplicate_down + missing_down before 200, released after 400.
    dup_rows = {
        r['frame']: r
        for r in frame_input_states(
            Clip(samples[:6], (_edge(200, 'w', True), _edge(400, 'w', False)), (), ()),
            samples[:6],
            held_before=frozenset({'w'}),
        )
    }
    assert dup_rows[1]['status'] == 'unknown' and set(dup_rows[1]['uncertain']['w']) == {'duplicate_down', 'missing_down'}
    assert dup_rows[3]['status'] == 'unknown' and dup_rows[3]['uncertain']['w'] == ['duplicate_down']
    assert dup_rows[5]['status'] == 'released' and dup_rows[5]['last_release_ms'] == 400 and dup_rows[5]['idle_ms'] == 100


def test_transfer_idle_no_prior_press_and_continued_boundaries():
    samples = tuple(_sample(i, i * 100) for i in range(10))
    edges_with_a = (_edge(10, 'a', True), _edge(30, 'a', False), _edge(100, 'w', True), _edge(400, 'w', False, transferred=True))
    edges_only_w = (_edge(100, 'w', True), _edge(400, 'w', False, transferred=True))

    # 1. Player covers transfer (390..590): at 500ms must NOT claim idle=470ms from a@30, must NOT treat transfer as up.
    p_cover = dict(from_ms=0, through_ms=900, incomplete=False, actions=[dict(control='w', at_ms=390, duration_ms=200)])
    row_390 = frame_input_states(Clip(samples, edges_with_a, (), (), p_cover), [samples[5]])[0]
    lbl_390 = format_frame_input_label(row_390)
    assert row_390['status'] == 'released' and row_390['held'] == []
    assert row_390['player_held'] == ['w'] and row_390['transferred'] == [['w', 400]]
    assert 'idle_ms' not in row_390 and 'last_release_ms' not in row_390
    assert 'idle=' not in lbl_390 and 'last_up=a@30' not in lbl_390 and 'no_prior_press' not in lbl_390
    assert 'transferred=w@400' in lbl_390 and 'player_held=[w]' in lbl_390

    # Without any earlier 'a' key, neither 500ms (player holding) nor 700ms (after player up@590) may say no_prior_press.
    only_w_rows = frame_input_states(Clip(samples, edges_only_w, (), (), p_cover), [samples[5], samples[7]])
    for row in only_w_rows:
        lbl = format_frame_input_label(row)
        assert row['status'] == 'released' and 'idle_ms' not in row and row['transferred'] == [['w', 400]]
        assert 'no_prior_press' not in lbl

    # 2. Player span 480..680 starts AFTER transfer@400: cannot explain transfer@400, yet preserves real player_held=[w].
    p_late = dict(from_ms=0, through_ms=900, incomplete=False, actions=[dict(control='w', at_ms=480, duration_ms=200)])
    row_480 = frame_input_states(Clip(samples, edges_with_a, (), (), p_late), [samples[5]])[0]
    lbl_480 = format_frame_input_label(row_480)
    assert row_480['status'] == 'unknown' and row_480['held'] == []
    assert row_480['uncertain'] == {'w': ['transferred_to_player']}
    assert row_480['player_held'] == ['w'] and 'idle_ms' not in row_480
    assert 'unknown[transferred_to_player:w]' in lbl_480 and 'player_held=[w]' in lbl_480

    # 3. continued=True boundaries:
    # 3a. Valid continued=True from from_ms=0 covering 0..590 explains transfer@400 and is not same_ms_edge at ms=0.
    p_cont_ok = dict(from_ms=0, through_ms=900, incomplete=False,
                     actions=[dict(control='w', at_ms=0, duration_ms=590, continued=True)])
    cont_ok = frame_input_states(Clip(samples, edges_only_w, (), (), p_cont_ok), [samples[0], samples[5]])
    assert cont_ok[0]['status'] == 'released' and cont_ok[0]['player_held'] == ['w']
    assert cont_ok[1]['status'] == 'released' and cont_ok[1]['player_held'] == ['w'] and cont_ok[1]['transferred'] == [['w', 400]]

    # 3b. Late continued=True at at_ms=480 (> from_ms=0 and > transfer@400) does NOT explain transfer@400 and is same_ms at 480.
    p_cont_late = dict(from_ms=0, through_ms=900, incomplete=False,
                       actions=[dict(control='w', at_ms=480, duration_ms=200, continued=True)])
    cont_late_500 = frame_input_states(Clip(samples, edges_only_w, (), (), p_cont_late), [samples[5]])[0]
    assert cont_late_500['status'] == 'unknown' and cont_late_500['uncertain'] == {'w': ['transferred_to_player']}
    assert cont_late_500['player_held'] == ['w']
    cont_late_480 = frame_input_states(Clip((_sample(48, 480),), (), (), (), p_cont_late), [_sample(48, 480)])[0]
    assert cont_late_480['status'] == 'unknown' and cont_late_480['uncertain'] == {'w': ['same_ms_edge']}

    # 3c. Trimmed player window from_ms=450 > transfer@400 cannot explain transfer@400 even with continued=True.
    p_cont_trim = dict(from_ms=450, through_ms=900, incomplete=False,
                       actions=[dict(control='w', at_ms=450, duration_ms=200, continued=True)])
    cont_trim = frame_input_states(Clip(samples, edges_only_w, (), (), p_cont_trim), [samples[5]])[0]
    assert cont_trim['status'] == 'unknown' and cont_trim['uncertain'] == {'w': ['transferred_to_player']}
    assert cont_trim['player_held'] == ['w']

    # 4. Player activity between Actor's last clean release (30ms) and frame (100ms) suppresses cross-input idle_ms.
    p_cross = dict(from_ms=0, through_ms=900, incomplete=False, actions=[dict(control='d', at_ms=40, duration_ms=20)])
    cross_row = frame_input_states(Clip(samples, (_edge(10, 'a', True), _edge(30, 'a', False)), (), (), p_cross), [samples[1]])[0]
    assert cross_row['status'] == 'released' and cross_row['last_release_ms'] == 30 and 'idle_ms' not in cross_row


def test_camera_pan_never_claims_between_bucket_impulses_or_camera_pan_only_when_unknown_or_player_held():
    s = (_sample(1, 150), _sample(2, 200), _sample(3, 250))
    cam_edges = (_edge(150, 'move_relative', False, dx=20), _edge(250, 'move_relative', False, dx=25))

    # Clean clip: exact impulses at 150 and 250 have camera_pan_only; intermediate 200ms in same 500ms bucket does NOT.
    clean = frame_input_states(Clip(s, cam_edges, (), ()), s)
    assert clean[0]['camera_pan'] is True and 'camera_pan_only' in format_frame_input_label(clean[0])
    assert 'camera_pan' not in clean[1] and 'camera_pan' not in format_frame_input_label(clean[1])
    assert clean[2]['camera_pan'] is True and 'camera_pan_only' in format_frame_input_label(clean[2])

    # Unknown (truncated) clip: exact impulse at 150 uses 'camera_pan', NEVER 'camera_pan_only'.
    trunc = frame_input_states(Clip(s, cam_edges, (), (), inputs_truncated=True), [s[0]])[0]
    lbl_trunc = format_frame_input_label(trunc)
    assert trunc['status'] == 'unknown' and trunc['camera_pan'] is True
    assert 'camera_pan' in lbl_trunc and 'camera_pan_only' not in lbl_trunc

    # Player holding 'w' during exact camera impulse at 150: uses 'camera_pan', NEVER 'camera_pan_only'.
    p_hold = dict(from_ms=0, through_ms=300, incomplete=False, actions=[dict(control='w', at_ms=100, duration_ms=120)])
    p_row = frame_input_states(Clip(s, cam_edges, (), (), p_hold), [s[0]])[0]
    lbl_p = format_frame_input_label(p_row)
    assert p_row['status'] == 'released' and p_row['player_held'] == ['w'] and p_row['camera_pan'] is True
    assert 'camera_pan' in lbl_p and 'camera_pan_only' not in lbl_p
