"""Regression tests for per-frame actual held/released/unknown input alignment in review.timeline."""
from __future__ import annotations

from dataclasses import replace
import json
from threading import Event

import pytest

from src.computer_use.fast_actor.learning.frame_input_evidence import frame_input_states
from src.computer_use.fast_actor.learning.recording_types import Clip, Edge, Sample
from src.computer_use.fast_actor.learning.review import Assessment, INSTRUCTIONS, review_episode, timeline
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.trajectory import Motion
from tests.test_computer_use_review_evidence import _assessment_payload


def _sample(frame: int, ms: int, *, policy: int = 1, segment: int = 1,
            level: float | None = 1.0, loss: Loss | None = None) -> Sample:
    return Sample(frame, ms, policy, b'\xff\xd8\xff\xd9', level, loss, Motion(), segment)


def _edge(ms: int, key: str, down: bool, *, policy: int = 1,
          transferred: bool = False, origin: str | None = 'keys', dx: int = 0, dy: int = 0) -> Edge:
    return Edge(ms, policy, key, down, dx, dy, transferred=transferred, origin=origin)


def _press(key: str, down_ms: int, up_ms: int, *, policy: int = 1, origin: str = 'keys') -> list[Edge]:
    return [_edge(down_ms, key, True, policy=policy, origin=origin),
            _edge(up_ms, key, False, policy=policy, origin=origin)]


def _r200_clip(*, inputs_truncated: bool = False) -> Clip:
    """Exact R200 excerpt from hold-vs-policy-200.json (F7790-7807 5.598s gap under policy 34)."""
    loss_1 = Loss(frame=7829, at_ms=143931, confirmed_ms=143983, before=0.725, after=0.6125)
    loss_2 = Loss(frame=7912, at_ms=145349, confirmed_ms=145484, before=0.4625, after=0.1875)
    samples = (
        _sample(7454, 137020, policy=34, segment=204, level=0.9625),
        _sample(7492, 137850, policy=34, segment=205, level=0.85),
        _sample(7506, 138116, policy=34, segment=205, level=0.85),
        _sample(7582, 139485, policy=34, segment=206, level=0.85),
        _sample(7609, 139949, policy=34, segment=206, level=0.85),
        _sample(7790, 143233, policy=34, segment=213, level=0.725),
        _sample(7807, 143548, policy=34, segment=214, level=0.725),
        _sample(7829, 143931, policy=34, segment=214, level=0.6125, loss=loss_1),
        _sample(7912, 145349, policy=34, segment=216, level=0.1875, loss=loss_2),
        _sample(7924, 145610, policy=34, segment=216, level=0.1875),
        _sample(7952, 146149, policy=34, segment=217, level=0.1875),
        _sample(7966, 146416, policy=35, segment=217, level=0.1875),
    )
    edges = (
        _edge(136351, 'w', True, policy=34),
        _edge(136361, 'a', True, policy=34),
        _edge(137384, 'a', False, policy=34),
        _edge(137396, 'w', False, policy=34),
        _edge(138028, 'w', True, policy=34),
        _edge(138218, 'a', True, policy=34),
        _edge(139926, 'a', False, policy=34),
        _edge(139939, 'w', False, policy=34),
        _edge(145537, 's', True, policy=34, origin='reflex:cue:0:s:below:left_bar'),
        _edge(145548, 'shift', True, policy=34, origin='reflex:cue:0:s:below:left_bar'),
        _edge(145638, 'shift', False, policy=34, origin='reflex:cue:0:s:below:left_bar'),
        _edge(145799, 's', False, policy=34, origin='reflex:cue:0:s:below:left_bar'),
        _edge(145997, 'r', True, policy=34, origin='reflex:cue:0:s:below:left_bar'),
        _edge(146205, 'r', False, policy=34, origin='reflex:cue:0:s:below:left_bar'),
        _edge(146337, 'mouse_right', True, policy=35),
    )
    return Clip(samples, edges, (), (), inputs_truncated=inputs_truncated)


def test_r200_counterexample_5598ms_gap_with_policy_34():
    clip = _r200_clip(inputs_truncated=False)
    all_rows = {row['frame']: row for row in frame_input_states(clip, clip.samples)}

    # F7582 (139485ms, seg 206, policy 34): genuinely holding a+w across seg 205->206.
    assert all_rows[7582]['status'] == 'held'
    assert all_rows[7582]['held'] == ['a', 'w']
    assert all_rows[7582]['held_since'] == {'a': 138218, 'w': 138028}

    # F7790 (143233ms) and F7807 (143548ms): policy is still 34, but both a and w were released at 139926/139939.
    for fid, expected_idle in ((7790, 3294), (7807, 3609)):
        row = all_rows[fid]
        assert row['policy'] == 34
        assert row['status'] == 'released'
        assert row['held'] == []
        assert row['last_release_ms'] == 139939
        assert row['recent_releases'] == [['a', 139926], ['w', 139939]]
        assert row['idle_ms'] == expected_idle
        assert row['next_press'] == 's' and row['next_press_ms'] == 145537

    images, payload, displayed = timeline(clip, max_frames=18)
    by_frame = {row['frame']: row for row in payload['frame_inputs']}
    labels = {row['frame']: img[0] for row, img in zip(payload['frame_inputs'], images)}

    assert [row['frame'] for row in payload['frame_inputs']] == payload['displayed_frame_ids']
    assert displayed == set(by_frame)
    assert by_frame[7454]['status'] == 'held' and by_frame[7454]['held'] == ['a', 'w']
    assert 'actor_keys=held[a@136361,w@136351]' in labels[7454]

    # Every displayed frame inside the 5.598s gap (including F7807/F7829/F7912) shows released + exact idle gap.
    gap_displayed = [fid for fid, row in by_frame.items() if 139939 < row['ms'] < 145537]
    assert {7807, 7829, 7912} <= set(gap_displayed)
    for fid in gap_displayed:
        assert by_frame[fid]['policy'] == 34
        assert by_frame[fid]['status'] == 'released' and by_frame[fid]['held'] == []
        assert by_frame[fid]['recent_releases'] == [['a', 139926], ['w', 139939]]
        assert 'actor_keys=released' in labels[fid]
        assert 'a@139926,w@139939' in labels[fid]
        assert 'next=s@145537' in labels[fid]

    # Matches timed_losses.held == [] and actor_gap.idle_before_loss_ms.
    losses = {e['frame']: e for e in payload['timed_losses']}
    assert losses[7829]['held'] == [] and losses[7829]['actor_gap']['idle_before_loss_ms'] == 3992
    assert by_frame[7829]['status'] == 'released' and by_frame[7829]['idle_ms'] == 3992
    assert losses[7912]['held'] == [] and losses[7912]['actor_gap']['idle_before_loss_ms'] == 5410
    assert by_frame[7912]['status'] == 'released' and by_frame[7912]['idle_ms'] == 5410

    # F7924 (145610ms): reflex chord s+shift held.
    assert by_frame[7924]['status'] == 'held' and by_frame[7924]['held'] == ['s', 'shift']
    # F7966 (146416ms): mouse_right pressed at 146337 without a release edge -> missing_up (unknown, not certain).
    assert by_frame[7966]['status'] == 'unknown'
    assert by_frame[7966]['held'] == []
    assert by_frame[7966]['uncertain'] == {'mouse_right': ['missing_up']}
    assert 'actor_keys=unknown[missing_up:mouse_right]' in labels[7966]

    # Truncated rolling-clip variant: never claims certainty, yet still shows retained releases & empty observed holds.
    trunc_images, trunc_payload, _ = timeline(_r200_clip(inputs_truncated=True), max_frames=18)
    trunc_by_frame = {row['frame']: row for row in trunc_payload['frame_inputs']}
    trunc_labels = {row['frame']: img[0] for row, img in zip(trunc_payload['frame_inputs'], trunc_images)}
    assert trunc_by_frame[7807]['status'] == 'unknown'
    assert 'inputs_truncated' in trunc_by_frame[7807]['unknown_reasons']
    assert 'idle_ms' not in trunc_by_frame[7807]
    assert trunc_by_frame[7807]['held'] == []
    assert trunc_by_frame[7807]['recent_releases'] == [['a', 139926], ['w', 139939]]
    assert 'unknown[inputs_truncated]' in trunc_labels[7807]
    assert 'a@139926,w@139939' in trunc_labels[7807]


def test_long_hold_across_segments_and_beyond_40_100_input_cap():
    # Early long hold (1000..9000ms) across segments 1->2->3 and policies 1->2,
    # followed by 120 later taps so BOTH 40-window and 100-window caps drop the early hold from payload['inputs'].
    samples = (
        _sample(1, 500, policy=1, segment=1),
        _sample(2, 2000, policy=1, segment=1),
        _sample(3, 5000, policy=1, segment=2),
        _sample(4, 8500, policy=2, segment=3),
        _sample(5, 9500, policy=2, segment=3),
        _sample(6, 25000, policy=3, segment=4),
    )
    edges = [
        _edge(1000, 'w', True, policy=1),
        _edge(1000, 'a', True, policy=1),
        _edge(9000, 'a', False, policy=2),
        _edge(9000, 'w', False, policy=2),
    ]
    for idx in range(120):
        t = 10000 + idx * 100
        edges.extend(_press('j', t, t + 40, policy=3))
    clip = Clip(samples, tuple(edges), (), ())

    for cap in (None, 18, 10):
        images, payload, _ = timeline(clip, max_frames=cap)
        assert payload['omitted_earlier_inputs'] > 0
        assert all(w['down'] >= 10000 for w in payload['inputs'])

        by_frame = {row['frame']: row for row in payload['frame_inputs']}
        labels = {row['frame']: img[0] for row, img in zip(payload['frame_inputs'], images)}
        for fid in (2, 3, 4):
            if fid in by_frame:
                assert by_frame[fid]['status'] == 'held'
                assert by_frame[fid]['held'] == ['a', 'w']
                assert by_frame[fid]['held_since'] == {'a': 1000, 'w': 1000}
                assert 'actor_keys=held[a@1000,w@1000]' in labels[fid]
        if 1 in by_frame:
            assert by_frame[1]['status'] == 'released' and by_frame[1]['held'] == []
            assert by_frame[1]['next_press_ms'] == 1000
        if 5 in by_frame:
            assert by_frame[5]['status'] == 'released' and by_frame[5]['last_release_ms'] == 9000
            assert by_frame[5]['idle_ms'] == 500


def test_segments_clip_after_and_compact_review_modes():
    samples = tuple(
        _sample(i, i * 100, policy=1 if i < 12 else 2, segment=1 + i // 8,
                level=0.5 if i == 15 else 1.0,
                loss=Loss(15, 1500, 1550, 1.0, 0.5) if i == 15 else None)
        for i in range(1, 26)
    )
    edges = tuple(
        _press('w', 250, 1150, policy=1)  # spans segment 1 -> segment 2
        + _press('d', 1850, 2250, policy=2)  # segment 3
    )
    clip = Clip(samples, edges, (), ())

    for cap in (None, 18, 14, 10):
        images, payload, displayed = timeline(clip, max_frames=cap)
        assert len(images) == len(payload['displayed_frame_ids']) == len(payload['frame_inputs'])
        assert [r['frame'] for r in payload['frame_inputs']] == payload['displayed_frame_ids']
        assert set(payload['displayed_frame_ids']) == displayed
        by_frame = {r['frame']: r for r in payload['frame_inputs']}
        if 15 in by_frame:
            assert by_frame[15]['status'] == 'released' and by_frame[15]['idle_ms'] == 350

    # Trimmed segment clip via clip.after(4): cuts after w@250 down, leaving orphan up@1150 + inputs_truncated.
    trimmed = clip.after(4)
    assert trimmed.inputs_truncated is True
    rows = {r['frame']: r for r in frame_input_states(trimmed, trimmed.samples)}
    # Before orphan release at 1150: missing_down + inputs_truncated.
    assert rows[6]['status'] == 'unknown'
    assert rows[6]['held'] == []
    assert rows[6]['uncertain'] == {'w': ['missing_down']}
    assert set(rows[6]['unknown_reasons']) == {'inputs_truncated', 'missing_down'}
    # After 1150 release: w cleanly released at 1150, still unknown due to inputs_truncated.
    assert rows[15]['status'] == 'unknown'
    assert rows[15]['held'] == []
    assert rows[15]['recent_releases'] == [['w', 1150]]
    assert rows[15]['unknown_reasons'] == ['inputs_truncated']


def test_uncertainty_boundaries_and_camera_separation():
    # 1. Missing down, missing up, duplicate down, same-ms edge, zero-duration, reversed timestamps.
    samples = (
        _sample(1, 100),  # same_ms on down of a (100..500) & zero-dur z (100..100)
        _sample(2, 150),  # inside duplicate_down of d (100, 200, 500) + missing_down of m (up=300)
        _sample(3, 300),  # inside d (200..500 dup), same_ms on m (up=300), after open u (down=250, up=None)
        _sample(4, 500),  # same_ms on up of a & d
        _sample(5, 600),  # after a/d/m released, still missing_up on u & reversed r (down=580, up=520)
    )
    edges = (
        _edge(100, 'a', True), _edge(500, 'a', False),
        _edge(100, 'z', True), _edge(100, 'z', False),
        _edge(100, 'd', True), _edge(200, 'd', True), _edge(500, 'd', False),
        _edge(300, 'm', False),
        _edge(250, 'u', True),
        _edge(580, 'r', True), _edge(520, 'r', False),
    )
    rows = {r['frame']: r for r in frame_input_states(Clip(samples, edges, (), ()), samples)}

    assert rows[1]['status'] == 'unknown'
    assert 'same_ms_edge' in rows[1]['uncertain']['a']
    assert set(rows[1]['uncertain']['z']) >= {'same_ms_edge', 'ambiguous_duration'}
    assert rows[1]['uncertain']['m'] == ['missing_down']

    assert rows[2]['status'] == 'unknown'
    assert rows[2]['held'] == ['a']  # a IS cleanly bracketed (100 < 150 < 500)
    assert rows[2]['uncertain']['d'] == ['duplicate_down']
    assert rows[2]['uncertain']['m'] == ['missing_down']

    assert rows[3]['status'] == 'unknown'
    assert rows[3]['held'] == ['a']
    assert rows[3]['uncertain']['u'] == ['missing_up']
    assert set(rows[3]['uncertain']['m']) == {'missing_down', 'same_ms_edge'}

    assert rows[4]['status'] == 'unknown'
    assert 'same_ms_edge' in rows[4]['uncertain']['a']
    assert 'same_ms_edge' in rows[4]['uncertain']['d']

    assert rows[5]['status'] == 'unknown'
    assert rows[5]['uncertain']['u'] == ['missing_up']
    assert rows[5]['uncertain']['r'] == ['ambiguous_duration']

    # 2. Player transfer unattributed vs accounted by complete player_actions, plus incomplete player journal.
    t_samples = (_sample(1, 250), _sample(2, 400), _sample(3, 500), _sample(4, 800))
    t_edges = (_edge(100, 'w', True), _edge(400, 'w', False, transferred=True))

    no_player = {r['frame']: r for r in frame_input_states(Clip(t_samples, t_edges, (), ()), t_samples)}
    assert no_player[1]['status'] == 'held' and no_player[1]['held'] == ['w']
    assert no_player[2]['status'] == 'unknown'
    assert set(no_player[2]['uncertain']['w']) == {'same_ms_edge', 'transferred_to_player'}
    assert no_player[3]['status'] == 'unknown'
    assert no_player[3]['uncertain'] == {'w': ['transferred_to_player']}
    assert 'recent_releases' not in no_player[3]
    assert no_player[4]['status'] == 'unknown'
    assert no_player[4]['uncertain'] == {'w': ['transferred_to_player']}

    complete_player = dict(
        source='player', from_ms=0, through_ms=900, frame_ms=900, incomplete=False, omitted=0,
        actions=[dict(control='w', at_ms=390, duration_ms=310, continued=False, held=False)],
    )
    with_player = {
        r['frame']: r
        for r in frame_input_states(Clip(t_samples, t_edges, (), (), player_actions=complete_player), t_samples)
    }
    assert with_player[3]['status'] == 'released' and with_player[3]['held'] == []
    assert with_player[3]['player_held'] == ['w']
    assert with_player[4]['status'] == 'released' and with_player[4]['held'] == []
    assert 'player_held' not in with_player[4]

    partial_player = dict(complete_player, through_ms=450)
    partial_rows = {
        r['frame']: r
        for r in frame_input_states(Clip(t_samples, t_edges, (), (), player_actions=partial_player), t_samples)
    }
    assert partial_rows[3]['status'] == 'unknown'
    assert set(partial_rows[3]['unknown_reasons']) >= {'player_incomplete', 'transferred_to_player'}

    # Player action landing on the exact same ms as the frame -> same_ms_edge.
    same_ms_player = dict(
        source='player', from_ms=0, through_ms=900, frame_ms=900, incomplete=False, omitted=0,
        actions=[dict(control='k', at_ms=500, duration_ms=100, continued=False, held=False)],
    )
    same_rows = {
        r['frame']: r
        for r in frame_input_states(Clip(t_samples, (), (), (), player_actions=same_ms_player), t_samples)
    }
    assert same_rows[3]['status'] == 'unknown'
    assert same_rows[3]['uncertain'] == {'k': ['same_ms_edge']}

    # 3. Camera pan (move_relative) is never treated as a held key, and intermediate frames in a 500ms bucket do not claim dispatch.
    cam_clip = Clip(
        (_sample(1, 150), _sample(2, 200), _sample(3, 600)),
        (_edge(150, 'move_relative', False, dx=40, dy=0), _edge(250, 'move_relative', False, dx=35, dy=0)),
        (), (),
    )
    cam_images, cam_payload, _ = timeline(cam_clip)
    cam_rows = {r['frame']: r for r in cam_payload['frame_inputs']}
    assert cam_rows[1]['status'] == 'released' and cam_rows[1]['held'] == [] and cam_rows[1]['camera_pan'] is True
    assert cam_rows[2]['status'] == 'released' and cam_rows[2]['held'] == [] and 'camera_pan' not in cam_rows[2]
    assert cam_rows[3]['status'] == 'released' and cam_rows[3]['held'] == [] and 'camera_pan' not in cam_rows[3]
    assert 'camera_pan_only' in cam_images[0][0]
    assert 'camera_pan' not in cam_images[1][0]


def test_review_episode_preserves_constraints_and_does_not_rewrite_hypotheses():
    clip = _r200_clip(inputs_truncated=False)
    captured: list[tuple[str, list[tuple[str, str, str]], dict]] = []
    # Model output still mentions a hypothesis about holding keys in free text: review must NOT rewrite/block via keywords,
    # and hypotheses/context never alter sent-input evidence in frame_inputs.
    reply = _assessment_payload(evidence_frame=7912)
    reply['hypothesis'] = 'hypothesis only: maybe directional movement stuck'

    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)

    def fake_request(*, instructions, tool, prompt_text, images, cancel):
        captured.append((prompt_text, images, tool))
        return json.dumps(reply)

    client._request_function = fake_request
    context = {
        'goal': 'defeat boss',
        'untrusted_actor_trace': ['policy 34 inherited a+w and planned walking forward'],
        'prior_hypothesis': 'assumed a+w held through 7790-7807',
    }
    debrief = review_episode(client, clip, context, {}, Event(), controls=['a', 'w', 's', 'shift', 'r', 'mouse_right'])

    assert isinstance(debrief, Assessment)
    assert debrief.hypothesis == reply['hypothesis']
    assert 'frame_inputs' in INSTRUCTIONS and 'inherited holds' in INSTRUCTIONS
    assert len(captured) == 1
    sent_payload = json.loads(captured[0][0])
    sent_labels = [img[0] for img in captured[0][1]]
    by_frame = {r['frame']: r for r in sent_payload['frame_inputs']}
    assert by_frame[7807]['status'] == 'released' and by_frame[7807]['held'] == []
    assert by_frame[7829]['status'] == 'released' and by_frame[7829]['held'] == []
    assert any('Frame 7807,' in lbl and 'actor_keys=released' in lbl for lbl in sent_labels)
    assert 'frame_input_units' in sent_payload
