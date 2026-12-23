"""Offline regressions separating historical receipts (r166 fd4979e2, r167 f3b7cebb) from sampled r166 simulation."""
from __future__ import annotations

from types import SimpleNamespace

from jsonschema import Draft202012Validator
import pytest

from src.computer_use.fast_actor.learning.effect_evidence import CUE_EVENT_LIMITS
from src.computer_use.fast_actor.learning.incident_review import IncidentReview
from src.computer_use.fast_actor.learning.recording import Clip, Edge, Sample
from src.computer_use.fast_actor.learning.review import Assessment, evidence_constraints, timeline
from src.computer_use.realtime.bar_state import BarReading
from src.computer_use.realtime.color_cues import ColorCue
from src.computer_use.realtime.drive_feedback import ReactionEvidence
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.trajectory import Motion
from tests.test_computer_use_review_cue_evidence import _collect_enum_ints
from tests.test_computer_use_review_evidence import _assessment_payload


# Exact 36 sampled frames (3420..3510) from .runtime/cu-observe-ceb3f197/observations/20261223_015116_443_r166/frames.jsonl.
# Columns: (frame, ms, segment, resource_level, obscured, bar3_level, bar3_state, has_loss).
# Note: f3440 has NO sampled image; f3425 bar3=0.6739; f3428 resource=None/obscured=True; f3491..f3509 segment=29.
_R166_SAMPLED_FRAMES: tuple[tuple[int, int, int, float | None, bool, float, str, bool], ...] = (
    (3422, 62911, 28, 0.4125, False, 0.4022, 'above', False),
    (3425, 62962, 28, 0.4000, False, 0.6739, 'above', False),
    (3428, 63011, 28, None, True, 0.4022, 'above', False),
    (3431, 63062, 28, 0.4000, False, 0.4022, 'above', False),
    (3434, 63114, 28, 0.4125, False, 0.4022, 'above', False),
    (3436, 63145, 28, 0.4125, False, 0.4022, 'above', False),
    (3441, 63261, 28, 0.1250, False, 0.0978, 'low', False),
    (3444, 63312, 28, 0.1250, False, 0.0978, 'low', True),
    (3446, 63345, 28, 0.1250, False, 0.0978, 'low', False),
    (3448, 63378, 28, 0.1250, False, 0.0978, 'low', False),
    (3450, 63412, 28, 0.1250, False, 0.0978, 'low', False),
    (3452, 63446, 28, 0.1250, False, 0.0978, 'low', False),
    (3454, 63486, 28, 0.1250, False, 0.0978, 'low', False),
    (3459, 63562, 28, 0.1250, False, 0.0978, 'low', False),
    (3466, 63677, 28, 0.1250, False, 0.0978, 'low', False),
    (3468, 63711, 28, 0.1250, False, 0.0978, 'low', False),
    (3469, 63737, 28, 0.1250, False, 0.0978, 'low', False),
    (3471, 63763, 28, 0.1250, False, 0.0978, 'low', False),
    (3473, 63795, 28, 0.1250, False, 0.0978, 'low', False),
    (3475, 63828, 28, 0.1250, False, 0.0978, 'low', False),
    (3482, 63962, 28, 0.1250, False, 0.0978, 'low', False),
    (3483, 63987, 28, 0.1250, False, 0.0978, 'low', False),
    (3484, 64012, 28, 0.1250, False, 0.0978, 'low', False),
    (3486, 64045, 28, 0.1250, False, 0.0978, 'low', False),
    (3488, 64095, 28, 0.3250, False, 0.3152, 'low', False),
    (3490, 64140, 28, 0.3250, False, 0.3152, 'low', False),
    (3491, 64394, 29, 0.3250, False, 0.3152, 'low', False),
    (3492, 64440, 29, 0.3250, False, 0.3152, 'low', False),
    (3494, 64511, 29, 0.3250, False, 0.3152, 'low', False),
    (3496, 64545, 29, 0.3250, False, 0.3152, 'low', False),
    (3498, 64582, 29, 0.3250, False, 0.3152, 'low', False),
    (3500, 64610, 29, 0.3250, False, 0.3152, 'low', False),
    (3502, 64646, 29, 0.3250, False, 0.3152, 'low', False),
    (3504, 64677, 29, 0.3250, False, 0.3152, 'low', False),
    (3506, 64712, 29, 0.3250, False, 0.3152, 'low', False),
    (3509, 64762, 29, 0.3250, False, 0.3152, 'low', False),
)

# Exact 15 input edges (63172..64720ms) from r166 inputs.jsonl.
_R166_INPUT_EDGES: tuple[tuple[int, str, bool, str], ...] = (
    (63172, 'a', False, 'chunk'),
    (63245, 'mouse_left', True, 'chunk'),
    (63265, 'mouse_left', False, 'chunk'),
    (63277, 's', True, 'reflex:cue:0:s:below:left_bar'),
    (63287, 'shift', True, 'reflex:cue:0:s:below:left_bar'),
    (63370, 'shift', False, 'reflex:cue:0:s:below:left_bar'),
    (63535, 's', False, 'reflex:cue:0:s:below:left_bar'),
    (63693, 'r', True, 'reflex:cue:0:s:below:left_bar'),
    (63950, 'r', False, 'reflex:cue:0:s:below:left_bar'),
    (64046, 'mouse_right', True, 'chunk'),
    (64401, 'mouse_right', False, 'chunk'),
    (64404, 'mouse_left', True, 'chunk'),
    (64467, 'mouse_left', False, 'chunk'),
    (64627, 'mouse_left', True, 'chunk'),
    (64720, 'mouse_left', False, 'chunk'),
)

# Verbatim historical receipt event from fd4979e212474870b491a0ecbcc8a55e.json (pre-upgrade: no action_order/settled_bars).
_R166_HISTORICAL_RECEIPT_EVENT: dict = {
    'frame': 3440, 'policy': 19, 'hue': 0, 'cue_index': 3, 'region': [128, 623, 185, 12],
    'threshold': 0.38, 'control': 's', 'edge': 'below', 'pattern': 'left_bar',
    'delay_ms': 0, 'recovery_ms': 0, 'levels': [[3, 0.098]], 'age_ms': 41.66,
    'presses': {'s': 1, 'shift': 1, 'r': 1}, 'triggered': True, 'state': 'finished',
    'observed_bars': {'3': {'before': 0.098, 'after': 0.098, 'at_ms': 727}},
}

# Verbatim r167 receipt events from f3b7cebbaed04e2784735bedab7a6c32.json (interrupted / same-frame coalesced+cancelled).
_R167_HISTORICAL_RECEIPT_EVENTS: tuple[dict, ...] = (
    {
        'frame': 7425, 'policy': 60, 'hue': 0, 'cue_index': 3, 'region': [128, 623, 185, 12],
        'threshold': 0.38, 'control': 's', 'edge': 'below', 'pattern': 'left_bar',
        'delay_ms': 0, 'recovery_ms': 0, 'levels': [[3, 0.315]], 'age_ms': 8.42,
        'presses': {'s': 1, 'shift': 1}, 'triggered': True, 'state': 'interrupted',
        'action_order': [{'control': 's', 'at_ms': 16}, {'control': 'shift', 'at_ms': 27}],
    },
    {
        'frame': 7437, 'policy': 60, 'hue': 0, 'cue_index': 0, 'region': [440, 115, 430, 235],
        'threshold': 0.045, 'control': 'd', 'edge': 'rise', 'pattern': 'horizontal',
        'delay_ms': 0, 'recovery_ms': 0, 'levels': [[3, 0.315]], 'age_ms': 4.22,
        'presses': {'d': 1, 'shift': 1}, 'priority': 12, 'priority_ms': None,
        'triggered': True, 'state': 'interrupted',
        'action_order': [{'control': 'd', 'at_ms': 23}, {'control': 'shift', 'at_ms': 106}],
    },
    {
        'frame': 7453, 'policy': 60, 'hue': 0, 'cue_index': 0, 'region': [440, 115, 430, 235],
        'threshold': 0.045, 'control': 'd', 'edge': 'rise', 'pattern': 'horizontal',
        'delay_ms': 0, 'recovery_ms': 0, 'levels': [[3, 0.315]], 'age_ms': 5.53,
        'presses': {}, 'priority': 12, 'priority_ms': None,
        'state': 'coalesced', 'triggered': False,
    },
    {
        'frame': 7453, 'policy': 60, 'hue': 0, 'cue_index': 2, 'region': [440, 115, 430, 235],
        'threshold': 0.045, 'control': 's', 'edge': 'rise', 'pattern': 'horizontal',
        'delay_ms': 0, 'recovery_ms': 0, 'levels': [[3, 0.315]], 'age_ms': 5.53,
        'presses': {'s': 1, 'shift': 1}, 'priority': 12, 'priority_ms': None,
        'triggered': True, 'state': 'cancelled',
        'action_order': [{'control': 's', 'at_ms': 18}, {'control': 'shift', 'at_ms': 113}],
    },
)


def _r166_clip(cue_events: tuple[dict, ...]) -> Clip:
    region = (128, 623, 185, 12)
    samples = []
    for fid, ms, segment, level, obscured, bar_level, bar_state, has_loss in _R166_SAMPLED_FRAMES:
        loss = Loss(frame=3441, at_ms=63261, confirmed_ms=63312, before=0.4125, after=0.125) if has_loss else None
        bar = BarReading(index=3, region=region, level=bar_level, state=bar_state)
        samples.append(Sample(
            frame=fid, ms=ms, policy=19, jpeg=b'\xff\xd8\xff\xd9',
            level=level, loss=loss, motion=Motion((0.0, 0.0, 1.0), ()),
            segment=segment, obscured=obscured, resources=(bar,),
        ))
    edges = tuple(
        Edge(ms=ms, policy=19, key=key, down=down, dx=0, dy=0, origin=origin)
        for ms, key, down, origin in _R166_INPUT_EDGES
    )
    return Clip(tuple(samples), edges, (), (), cue_events=cue_events)


def _simulate_r166_sampled_reaction(*, inferred_trigger_ms: int = 63235, confirmations: int = 2) -> dict:
    """Sampled-frame simulation (NOT live device ground truth): replays 4-decimal frames.jsonl at 2 confirmations."""
    bar_cue = ColorCue(
        region=dict(x=128, y=623, width=185, height=12), hue=0,
        pattern='left_bar', below=0.38, control='s', hold_ms=258,
        confirmations=confirmations,
        follow_up=[
            dict(control='shift', at_ms=10, duration_ms=83),
            dict(control='r', at_ms=416, duration_ms=257),
        ],
    )
    dummy = ColorCue(region=dict(x=440, y=115, width=430, height=235), hue=0,
                     pattern='horizontal', rise=0.045, control='d')
    cues = [dummy, dummy, dummy, bar_cue]
    event = dict(
        frame=3440, policy=19, hue=0, cue_index=3, region=(128, 623, 185, 12),
        threshold=0.38, control='s', edge='below', pattern='left_bar',
        delay_ms=0, recovery_ms=0, levels=((3, 0.0978),), age_ms=41.66,
        presses={'s': 1, 'shift': 1, 'r': 1}, triggered=True, state='active',
    )
    ev = ReactionEvidence()
    ev.begin(
        event, cues,
        SimpleNamespace(seq=3440, revision=1, captured=inferred_trigger_ms / 1000.0,
                        match=SimpleNamespace(cue_levels=((3, 0.0978),))),
        reflex_triggers=1,
    )
    ops = [
        (ms, 0, 'edge', (key, down, origin)) for ms, key, down, origin in _R166_INPUT_EDGES if ms >= 63277
    ] + [
        (ms, 1, 'frame', (fid, bar_level))
        for fid, ms, _, _, _, bar_level, _, _ in _R166_SAMPLED_FRAMES if ms >= 63261
    ]
    ops.sort(key=lambda item: (item[0], item[1]))
    for ms, _, kind, payload in ops:
        if kind == 'edge':
            key, down, origin = payload
            is_reaction = origin.startswith('reflex:cue:')
            if is_reaction and not down and key == 'r':
                event['state'] = 'finished'
            ev.record_edge(
                key, down, ms / 1000.0,
                active_event=event if is_reaction and event['state'] == 'active' else None,
                source='base' if origin == 'chunk' else origin,
                reflex_triggers=1,
            )
        else:
            fid, bar_level = payload
            ev.observe(
                cues,
                SimpleNamespace(seq=fid, revision=1, captured=ms / 1000.0,
                                match=SimpleNamespace(cue_levels=((3, bar_level),))),
                reflex_triggers=1,
            )
    return event


@pytest.mark.parametrize('max_frames', [None, 18, 10])
def test_historical_r166_receipt_passes_through_verbatim_without_backfilling_or_expanding_frames(max_frames):
    clip_hist = _r166_clip((_R166_HISTORICAL_RECEIPT_EVENT,))
    clip_empty = _r166_clip(())

    _, payload, frames = timeline(clip_hist, max_frames=max_frames)
    _, payload_empty, frames_empty = timeline(clip_empty, max_frames=max_frames)

    assert frames == frames_empty
    assert 3440 not in frames and 3440 not in payload['displayed_frame_ids']
    assert payload['cue_event_limits'] == CUE_EVENT_LIMITS
    assert payload['cue_events'] == [_R166_HISTORICAL_RECEIPT_EVENT]
    # Historical receipt has only observed_bars 0.098->0.098@727ms; never backfill missing fields.
    ev = payload['cue_events'][0]
    assert 'action_order' not in ev
    assert 'finished_at_ms' not in ev
    assert 'settled_bars' not in ev


@pytest.mark.parametrize('max_frames', [None, 18, 10])
def test_r166_sampled_simulation_preserves_delayed_observation_and_forbids_undisplayed_f3440(max_frames):
    simulated_event = _simulate_r166_sampled_reaction(inferred_trigger_ms=63235, confirmations=2)
    clip_sim = _r166_clip((simulated_event,))
    clip_empty = _r166_clip(())

    _, payload, frames = timeline(clip_sim, max_frames=max_frames)
    _, payload_empty, frames_empty = timeline(clip_empty, max_frames=max_frames)

    assert frames == frames_empty
    assert payload['displayed_frame_ids'] == payload_empty['displayed_frame_ids']
    assert 3440 not in frames and 3440 not in payload['displayed_frame_ids']

    ev = payload['cue_events'][0]
    assert ev['frame'] == 3440
    assert [step['control'] for step in ev['action_order']] == ['s', 'shift', 'r']
    assert ev['finished_at_ms'] == 715
    assert ev['observed_bars'][3] == dict(before=0.0978, after=0.0978, at_ms=752)
    settled = ev['settled_bars'][3]
    assert settled['initial_frame'] == 3483
    assert settled['onset_frame'] == 3488
    assert settled['frame'] == 3490
    assert settled['after'] == 0.3152
    assert settled['after_finish_ms'] == 190
    assert settled['relation'] == 'post_action_observation'
    assert settled['source'] == dict(cue_index=3, region=(128, 623, 185, 12), hue=0, pattern='left_bar')
    assert settled['intervening_presses'] == [dict(control='mouse_right', at_ms=811, source='base')]

    schema = Assessment.model_json_schema()
    evidence_constraints(frames, clip_sim, controls=['s', 'shift', 'r', 'mouse_right'])(schema)
    assert 3440 not in _collect_enum_ints(schema)
    assert not Draft202012Validator(schema).is_valid(_assessment_payload(evidence_frame=3440))
    with pytest.raises(ValueError, match='3440'):
        Assessment.model_validate(_assessment_payload(evidence_frame=3440)).check(frames, set(), clip=clip_sim)
    with pytest.raises(ValueError, match='3440'):
        IncidentReview(
            state='danger', evidence_frame=3440, evidence='trigger frame',
            response_effect='none', next_test='check', verify='check', designs=[],
        ).check(frames, clip=clip_sim)


@pytest.mark.parametrize('max_frames', [None, 18, 10])
def test_r167_receipt_interrupted_and_same_frame_coalesced_cancelled_preserves_order_without_fabricated_completion(max_frames):
    # Sampled clip frames intentionally omit telemetry-only frames 7425, 7437, 7453.
    samples = tuple(
        Sample(
            frame=fid, ms=fid * 16, policy=60, jpeg=b'\xff\xd8\xff\xd9',
            level=0.325, loss=None, motion=Motion((0.0, 0.0, 1.0), ()), segment=1,
        )
        for fid in (7420, 7430, 7440, 7450, 7460)
    )
    clip = Clip(samples, (), (), (), cue_events=_R167_HISTORICAL_RECEIPT_EVENTS)
    _, payload, frames = timeline(clip, max_frames=max_frames)

    events = payload['cue_events']
    assert [(e['frame'], e['cue_index'], e['state'], e['triggered']) for e in events] == [
        (7425, 3, 'interrupted', True),
        (7437, 0, 'interrupted', True),
        (7453, 0, 'coalesced', False),
        (7453, 2, 'cancelled', True),
    ]
    # Interrupted/coalesced/cancelled reactions must never fabricate completion or bar feedback.
    for ev in events:
        assert 'finished_at_ms' not in ev
        assert 'observed_bars' not in ev
        assert 'settled_bars' not in ev
    assert [step['control'] for step in events[0]['action_order']] == ['s', 'shift']
    assert 'action_order' not in events[2]
    assert [step['control'] for step in events[3]['action_order']] == ['s', 'shift']

    for undisplayed in (7425, 7437, 7453):
        assert undisplayed not in frames
        assert undisplayed not in payload['displayed_frame_ids']
    schema = Assessment.model_json_schema()
    evidence_constraints(frames, clip, controls=['s', 'd', 'shift'])(schema)
    enum_ints = _collect_enum_ints(schema)
    assert not ({7425, 7437, 7453} & enum_ints)
