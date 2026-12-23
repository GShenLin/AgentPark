"""Offline contract tests for cue_events propagation, bounds, strict typing, and live-path integration."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json
from threading import Condition, Event
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from src.computer_use.fast_actor.learning.effect_evidence import CUE_EVENT_LIMITS, summarize_cue_events
from src.computer_use.fast_actor.learning.field_trials import DetectorBank
from src.computer_use.fast_actor.learning.incident_review import IncidentLearner, IncidentReview, analyze
from src.computer_use.fast_actor.learning.recording import Clip, Episode, Sample
from src.computer_use.fast_actor.learning.review import Assessment, review_episode, timeline
from src.computer_use.realtime.color_cues import CueEdge
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.trajectory import Motion
from src.providers.curl_transport import CurlTransportError
from tests.test_computer_use_review_evidence import _assessment_payload
from tests.test_computer_use_temporal_objects import BAR, SIZE, scene


def _minimal_clip(frame_ids: tuple[int, ...] = (100, 110, 120), *, cue_events: tuple[dict, ...] = ()) -> Clip:
    samples = tuple(
        Sample(
            frame=fid, ms=fid * 20, policy=1, jpeg=b'\xff\xd8\xff\xd9',
            level=0.5, loss=None, motion=Motion((0.0, 0.0, 1.0), ()), segment=1,
        )
        for fid in frame_ids
    )
    return Clip(samples, (), (), (), cue_events=cue_events)


def _collect_enum_ints(node: object) -> set[int]:
    found: set[int] = set()
    if isinstance(node, dict):
        if isinstance(node.get('enum'), list):
            for val in node['enum']:
                if isinstance(val, int) and not isinstance(val, bool):
                    found.add(val)
        for v in node.values():
            found.update(_collect_enum_ints(v))
    elif isinstance(node, list):
        for v in node:
            found.update(_collect_enum_ints(v))
    return found


def test_cue_event_limits_distinguishes_time_origins_incomplete_states_causation_and_images():
    assert 'ms since the trigger frame capture (NOT session-start ms)' in CUE_EVENT_LIMITS
    assert 'after_finish_ms is ms since reaction finish' in CUE_EVENT_LIMITS
    assert 'Do not fabricate or interpolate an absolute trigger time' in CUE_EVENT_LIMITS
    assert 'triggered=true does not prove every planned step fired' in CUE_EVENT_LIMITS
    assert 'Cancelled, interrupted, withdrawn, or missing follow-up readings prove no outcome' in CUE_EVENT_LIMITS
    assert 'never proof of causation or efficacy' in CUE_EVENT_LIMITS
    assert 'never replaces displayed images' in CUE_EVENT_LIMITS
    assert 'displayed_frame_ids' in CUE_EVENT_LIMITS


@pytest.mark.parametrize('max_frames', [None, 18, 14, 10])
def test_empty_cue_events_adds_zero_payload_overhead(max_frames):
    clip = _minimal_clip(cue_events=())
    _, payload, _ = timeline(clip, max_frames=max_frames)
    assert 'cue_events' not in payload
    assert 'cue_event_limits' not in payload


@pytest.mark.parametrize('bad_events', [None, 'not-a-seq', b'bytes', {'frame': 1}, (None,), ({'frame': 1}, 'bad')])
def test_summarize_cue_events_rejects_non_contract_inputs_without_silent_filtering(bad_events):
    with pytest.raises(TypeError):
        summarize_cue_events(bad_events, limit=10)


@pytest.mark.parametrize('bad_limit', [0, -1, True, False, '10', None])
def test_summarize_cue_events_rejects_invalid_limit(bad_limit):
    with pytest.raises(ValueError):
        summarize_cue_events((), limit=bad_limit)


@pytest.mark.parametrize('bad_event', [
    {'frame': 1, 'action_order': 's'},
    {'frame': 1, 'settled_bars': ['not-a-dict']},
    {'frame': 1, 'settled_bars': {3: 'not-a-dict'}},
    {'frame': 1, 'settled_bars': {3: {'intervening_presses': 'mouse_right'}}},
])
def test_summarize_cue_events_rejects_corrupted_nested_structures(bad_event):
    with pytest.raises(TypeError):
        summarize_cue_events((bad_event,), limit=10)


def test_cue_events_bounding_isolation_and_skip_noise_protection():
    many = tuple(dict(frame=100 + i, triggered=True, state='finished', presses={'r': 1}) for i in range(25))
    clip_many = _minimal_clip(cue_events=many)
    _, full_payload, _ = timeline(clip_many, max_frames=None)
    _, compact_payload, _ = timeline(clip_many, max_frames=18)
    assert [e['frame'] for e in full_payload['cue_events']] == [100 + i for i in range(9, 25)]
    assert [e['frame'] for e in compact_payload['cue_events']] == [100 + i for i in range(15, 25)]

    real_ev = dict(
        frame=105, triggered=True, state='finished', presses={'r': 1},
        action_order=[dict(control='r', at_ms=20)],
        observed_bars={0: dict(before=0.1, after=0.1, at_ms=200)},
        settled_bars={0: dict(after=0.32, intervening_presses=[dict(control='mouse_right', at_ms=250, source='base')])},
    )
    noisy = (real_ev,) + tuple(
        dict(frame=110 + i, triggered=False, state='cooldown', presses={}) for i in range(15)
    )
    bounded = summarize_cue_events(noisy, limit=10)
    assert len(bounded) == 10
    assert bounded[0]['frame'] == 105 and bounded[0]['triggered'] is True
    assert bounded[0]['settled_bars'][0]['after'] == 0.32
    assert [e['frame'] for e in bounded[1:]] == [110 + i for i in range(6, 15)]

    oversized = dict(
        real_ev,
        action_order=[dict(control='s', at_ms=i) for i in range(50)],
        settled_bars={
            0: dict(
                after=0.32,
                intervening_presses=[dict(control='mouse_right', at_ms=i, source='base') for i in range(20)],
            ),
        },
    )
    clip_iso = _minimal_clip(cue_events=(oversized,))
    _, iso_payload, _ = timeline(clip_iso, max_frames=18)
    copied = iso_payload['cue_events'][0]
    assert len(copied['action_order']) == 32
    assert len(copied['settled_bars'][0]['intervening_presses']) == 8
    copied['settled_bars'][0]['after'] = 0.99
    copied['action_order'][0]['control'] = 'mutated'
    assert clip_iso.cue_events[0]['settled_bars'][0]['after'] == 0.32
    assert clip_iso.cue_events[0]['action_order'][0]['control'] == 's'


def test_live_scheduler_runtime_path_feeds_3_decimal_cue_evidence_into_full_and_compact_review():
    """Verify the actual DriveScheduler -> stats()['cue_events'] -> Clip -> review_episode path."""
    clock = [10.0]
    area = Box(x=0, y=0, width=1280, height=720)
    device = SimpleNamespace(verify_reflex=lambda *args: True, check=lambda: None, reflex_edge=lambda k, down: None)
    scope = SimpleNamespace(max_ms=None, area=area, controls=['s', 'shift', 'r', 'mouse_right'])
    inputs = SimpleNamespace(dispatched=lambda *args: None)
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: clock[0])

    cue = dict(
        region=dict(x=128, y=623, width=185, height=12), hue=0, pattern='left_bar',
        below=0.38, confirmations=3, control='s', hold_ms=100, cooldown_ms=1000,
        follow_up=[dict(control='r', at_ms=120, duration_ms=100)],
    )
    base_chunk = dict(steps=[dict(control='mouse_right', at_ms=0, duration_ms=80)], repeat=True, repeat_from_ms=0, interval_ms=500)
    writer.pending = 1, Drive(view='pan', keys=[], cues=[cue], chunk=base_chunk)

    def tick(ms: int, *, seq: int, level: float, fired: bool = False):
        clock[0] = ms / 1000.0
        # Real ColorOnsets.levels rounds cue_levels to 3 decimal places.
        rounded = round(level, 3)
        match = DriveMatch(
            score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1,
            offset=None, status_revision=0, cue_levels=((0, rounded),),
            response_levels=((0, level),), cue_edges=(CueEdge(0),) if fired else (),
        )
        sig = Signal(revision=1, seq=seq, captured=clock[0], arrived=clock[0],
                     since=10.0, streak=2, match=match, controls=())
        writer.tick(sig, 1, Tuning(), lambda: False)

    tick(10000, seq=100, level=0.4022)
    tick(10100, seq=105, level=0.0978, fired=True)  # f105 not included in Clip.samples below
    tick(10225, seq=110, level=0.0978)
    tick(10330, seq=115, level=0.0978)  # reaction finishes at +230ms
    for i, ms in enumerate((10350, 10370, 10390), start=116):
        tick(ms, seq=i, level=0.0978)
    tick(10505, seq=120, level=0.0978)  # base chunk presses mouse_right
    for i, ms in enumerate((10540, 10560, 10580), start=121):
        tick(ms, seq=i, level=0.3152)

    live_events = tuple(writer.stats()['cue_events'])
    assert len(live_events) == 1
    assert live_events[0]['observed_bars'][0]['after'] == 0.098
    assert live_events[0]['settled_bars'][0]['after'] == 0.315

    # Clip contains sampled frames excluding trigger f105.
    clip = _minimal_clip((100, 110, 116, 118, 121, 123), cue_events=live_events)
    seen_prompts: list[str] = []
    seen_schemas: list[dict] = []

    class RetryStubClient:
        def __init__(self):
            self.calls = 0

        def structured_review(self, name, schema_cls, instructions, user_msg, *, images, prompt_text, cancel, constrain, validate):
            self.calls += 1
            schema = schema_cls.model_json_schema()
            constrain(schema)
            seen_schemas.append(schema)
            seen_prompts.append(prompt_text)
            if self.calls == 1:
                raise CurlTransportError('timeout')
            displayed = json.loads(prompt_text)['displayed_frame_ids']
            result = Assessment.model_validate(_assessment_payload(evidence_frame=displayed[-1]))
            validate(result)
            return result

    review_episode(RetryStubClient(), clip, {'goal': 'evaluate'}, {}, Event())
    assert len(seen_prompts) == 2
    for prompt, schema in zip(seen_prompts, seen_schemas, strict=True):
        parsed = json.loads(prompt)
        ev = parsed['cue_events'][0]
        assert ev['frame'] == 105
        assert [step['control'] for step in ev['action_order']] == ['s', 'r']
        assert ev['observed_bars']['0']['after'] == 0.098
        assert ev['settled_bars']['0']['after'] == 0.315
        assert ev['settled_bars']['0']['intervening_presses'][0]['control'] == 'mouse_right'
        assert parsed['cue_event_limits'] == CUE_EVENT_LIMITS
        assert 105 not in parsed['displayed_frame_ids']
        assert 105 not in _collect_enum_ints(schema)


def test_incident_review_deduplicates_cue_events_and_omits_when_empty():
    ev = dict(frame=105, triggered=True, state='finished', presses={'r': 1},
              action_order=[dict(control='r', at_ms=20)],
              observed_bars={0: dict(before=0.098, after=0.098, at_ms=200)})
    clip = _minimal_clip((100, 110, 120), cue_events=(ev,))
    seen_prompts: list[str] = []

    class StubClient:
        def structured_review(self, name, schema_cls, instructions, user_msg, *, images, prompt_text, cancel, constrain, validate):
            seen_prompts.append(prompt_text)
            displayed = json.loads(prompt_text)['displayed_frame_ids']
            review = IncidentReview(
                state='recovery', evidence_frame=displayed[-1],
                evidence='observed bar reading in displayed frames',
                response_effect='initial reading unchanged',
                next_test='recheck on isolated press', verify='check displayed frames',
                designs=[], hook_proposals=[], counter_proposals=[],
            )
            validate(review)
            return review

        def close(self):
            pass

    analyze(StubClient(), clip, {'controls': ['r'], 'cue_events': [{'frame': 9999}]}, Event())
    assert len(seen_prompts) == 1
    assert seen_prompts[0].count('"cue_events":') == 1
    assert seen_prompts[0].count('"cue_event_limits":') == 1
    parsed_direct = json.loads(seen_prompts[0])
    assert parsed_direct['cue_events'][0]['frame'] == 105

    for with_events in (True, False):
        ep = Episode(SIZE, BAR, (), frozenset(), {'w', 'd', 'r'})
        for i in range(110):
            rec = ep.sample(i, i * 65, scene(i, x=60, damage=True), 1)
            ep.incidents.observe(ep, rec)
        base_clip = ep.incidents.ready.popleft()
        ep.incidents.ready.append(replace(base_clip, cue_events=(ev,) if with_events else ()))
        worker_prompts: list[str] = []

        class WorkerClient(StubClient):
            def structured_review(self, name, schema_cls, instructions, user_msg, *, images, prompt_text, cancel, constrain, validate):
                worker_prompts.append(prompt_text)
                return super().structured_review(name, schema_cls, instructions, user_msg,
                                                 images=images, prompt_text=prompt_text,
                                                 cancel=cancel, constrain=constrain, validate=validate)

        worker = IncidentLearner(lambda: WorkerClient(), Event(), 'evaluate')
        worker.consult(ep, Condition(), DetectorBank(), 1, {})
        deadline = monotonic() + 3.0
        while monotonic() < deadline:
            with worker.lock:
                if not worker.active:
                    break
            sleep(0.01)
        worker.close()
        assert len(worker_prompts) == 1
        parsed = json.loads(worker_prompts[0])
        if with_events:
            assert worker_prompts[0].count('"cue_events":') == 1
            assert worker_prompts[0].count('"cue_event_limits":') == 1
            assert parsed['cue_event_limits'] == CUE_EVENT_LIMITS
        else:
            assert 'cue_events' not in parsed
            assert 'cue_event_limits' not in parsed


@pytest.mark.parametrize('which', ['observed', 'settled'])
def test_sealed_incident_clip_stays_frozen_when_second_sensor_confirms_or_settles_later(which):
    ep = Episode(SIZE, BAR, (), frozenset(), ['s', 'r'])
    clock = [10.0]
    device = SimpleNamespace(verify_reflex=lambda *args: True, check=lambda: None, reflex_edge=lambda *args: None)
    scope = SimpleNamespace(max_ms=None, area=Box(x=0, y=0, width=SIZE[0], height=SIZE[1]), controls=['s', 'r'])
    writer = DriveScheduler(device, SimpleNamespace(dispatched=lambda *args: None), 10.0, scope,
                            clock=lambda: clock[0], short=ep.short)
    cues = [
        dict(region=dict(x=12, y=12 + i * 24, width=100, height=12), hue=0, pattern='left_bar', below=0.3,
             confirmations=2 if i == 0 or which == 'settled' else 10, control=ctrl, hold_ms=80, cooldown_ms=1000)
        for i, ctrl in enumerate(['s', 'r'])
    ]
    writer.pending = 1, Drive(view='pan', keys=[], cues=cues)
    engine = SimpleNamespace(condition=Condition(), cancel=Event(), scheduler=writer, origin=10.0)
    sealed: list[tuple] = []

    def tick(i: int) -> None:
        clock[0] = 10.0 + i * 0.065
        levels = ((0, 0.4 if i < 77 else 0.1 if i < 82 else 0.5), (1, 0.41 if i < 87 else 0.64))
        match = DriveMatch(
            score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1, offset=None, status_revision=0,
            cue_levels=levels, response_levels=levels, cue_edges=(CueEdge(0),) if i == 77 else (),
        )
        sig = Signal(revision=1, seq=i, captured=clock[0], arrived=clock[0],
                     since=10.0, streak=2, match=match, controls=())
        writer.tick(sig, 1, Tuning(), lambda: False)
        engine.latest_frame = SimpleNamespace(seq=i, captured=clock[0], pixels=scene(i))
        engine.signal = sig

    def advance(*args, **kwargs) -> None:
        i = engine.signal.seq
        if ep.incidents.ready and not sealed:
            clip = ep.incidents.ready[0]
            sealed.append((clip, timeline(clip, max_frames=14)[1], deepcopy(clip.cue_events[0])))
        if i == 95:
            engine.cancel.set()
        else:
            tick(i + 1)

    ep.trails.observe = advance
    tick(1)
    ep.observe(engine, SimpleNamespace(viewport=lambda pixels: pixels))

    clip, before_payload, event_at_seal = sealed[0]
    after_payload = timeline(clip, max_frames=14)[1]
    active_payload = timeline(ep.clip(), max_frames=14)[1]
    field = f'{which}_bars'

    # Sealed clip stays completely frozen at [0] and never leaks out-of-clip f87/f88 sensor 1 updates.
    assert clip.samples[-1].frame == 86
    assert event_at_seal['frame'] == 77
    assert list(event_at_seal[field]) == [0]
    assert clip.cue_events[0] == event_at_seal
    assert before_payload['cue_events'][0] == event_at_seal
    assert after_payload['cue_events'][0] == event_at_seal
    assert before_payload['displayed_frame_ids'] == after_payload['displayed_frame_ids']

    # Ongoing episode still observes both sensors [0, 1].
    newest = ep.clip().cue_events[0]
    assert list(newest[field]) == [0, 1]
    assert active_payload['cue_events'][0] == newest


def test_reaction_evidence_publishes_new_snapshot_containers_on_every_update():
    from src.computer_use.realtime.color_cues import ColorCue
    from src.computer_use.realtime.drive_feedback import ReactionEvidence

    cues = [
        ColorCue(region=dict(x=12, y=12 + i * 24, width=100, height=12), hue=0,
                 pattern='left_bar', below=0.3, control=ctrl, confirmations=2 if i == 0 else 4)
        for i, ctrl in enumerate(['s', 'r'])
    ]
    event = dict(frame=10, state='active', presses={'s': 1})
    ev = ReactionEvidence()
    sig = lambda seq, t, lv: SimpleNamespace(seq=seq, revision=1, captured=t, match=SimpleNamespace(cue_levels=lv))
    ev.begin(event, cues, sig(10, 1.0, ((0, 0.1), (1, 0.4))))
    ev.record_edge('s', True, 1.01, active_event=event)
    order_snap = event['action_order']
    ev.record_edge('r', True, 1.05, active_event=event)
    assert event['action_order'] is not order_snap and len(order_snap) == 1

    event['state'] = 'finished'
    ev.observe(cues, sig(11, 1.10, ((0, 0.1), (1, 0.4))))
    ev.observe(cues, sig(12, 1.15, ((0, 0.1), (1, 0.4))))
    obs_snap = event['observed_bars']
    assert list(obs_snap) == [0]

    ev.observe(cues, sig(13, 1.20, ((0, 0.5), (1, 0.4))))
    ev.observe(cues, sig(14, 1.25, ((0, 0.5), (1, 0.4))))
    assert event['observed_bars'] is not obs_snap and list(obs_snap) == [0] and list(event['observed_bars']) == [0, 1]
    set_snap = event['settled_bars']
    assert list(set_snap) == [0]

    for k, t in enumerate((1.30, 1.35, 1.40, 1.45), start=15):
        ev.observe(cues, sig(k, t, ((0, 0.5), (1, 0.65))))
    assert event['settled_bars'] is not set_snap and list(set_snap) == [0] and list(event['settled_bars']) == [0, 1]
