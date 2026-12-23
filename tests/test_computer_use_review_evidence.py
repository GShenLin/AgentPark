"""Regression tests for ordered displayed evidence constraints in review structured requests."""
from __future__ import annotations

import json
from threading import Event
from types import SimpleNamespace

from jsonschema import Draft202012Validator
from pydantic import ValidationError
import pytest

from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.evidence_schema import ordered_frame_boxes
from src.computer_use.fast_actor.learning.incident_review import IncidentReview, analyze
from src.computer_use.fast_actor.learning.recording import Clip, Sample
from src.computer_use.fast_actor.learning.review import Assessment, evidence_constraints, review_episode
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.trajectory import Motion
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlResponse


def _clip(frame_ids: list[int], *, loss_frames: list[int] = ()) -> Clip:
    losses = {
        fid: Loss(frame=fid, at_ms=fid * 10, confirmed_ms=fid * 10 + 20, before=1.0, after=0.7)
        for fid in loss_frames
    }
    samples = tuple(
        Sample(
            frame=fid,
            ms=fid * 10,
            segment=1,
            jpeg=b'\xff\xd8\xff\xd9',
            level=0.7 if fid in losses else 1.0,
            loss=losses.get(fid),
            motion=Motion((0.0, 0.0, 1.0), ()),
            policy=1,
        )
        for fid in frame_ids
    )
    return Clip(samples, (), (), ())


def _assessment_payload(*, evidence_frame: int, encounters=(), designs=(), strikes=(), false_alarms=()) -> dict:
    return dict(
        outcome='defeat', evidence_frame=evidence_frame,
        terminal_evidence=dict(
            state='visible_defeat', source='displayed_frame', frame=evidence_frame,
            visible_fact='visible defeat screen after fatal impact',
        ),
        evidence='observed enemy swing and impact', hypothesis='guard was pressed after impact',
        uncertainty='camera turned during recovery', encounters=list(encounters),
        change='raise guard earlier on swing startup',
        plan=dict(objective='defend swing', tactic='time guard', verify='no HP drop', abandon_if='two hits'),
        designs=list(designs), public_question=None, resume=True,
        renewal=dict(basis='new_tactic', replaces=None, difference='tighter guard timing'),
        false_alarms=list(false_alarms), strikes=list(strikes), counter_proposals=[],
    )


def _encounter(first: int, last: int) -> dict:
    return dict(actor='boss', first=first, last=last, sequence='weapon raise to strike contact',
                result='contact', confidence='clear')


def _design(example: int, contact: int) -> dict:
    return dict(subject='boss_blade', method='pose', example=example, contact=contact,
                object_box=dict(left=100, top=100, right=300, bottom=300), search=None, hue=None,
                prediction='overhead swing lands')


def _strike(windup: int, contact: int) -> dict:
    return dict(move=None, name='overhead_swing', windup=windup,
                box=dict(left=100, top=100, right=300, bottom=300), contact=contact,
                outcome='hit', evidence='weapon raised then connects', clear=True)


def _allowed_pairs(defn: dict, start_key: str, end_key: str) -> set[tuple[int, int]]:
    branches = defn['anyOf'] if 'anyOf' in defn else [defn]
    pairs: set[tuple[int, int]] = set()
    for branch in branches:
        s_vals = branch['properties'][start_key]['enum']
        e_vals = branch['properties'][end_key]['enum']
        assert s_vals and e_vals and max(s_vals) < min(e_vals)
        for s in s_vals:
            for e in e_vals:
                assert (s, e) not in pairs
                pairs.add((s, e))
    return pairs


def _assert_strict_provider_schema(node: object) -> None:
    if isinstance(node, dict):
        for forbidden in ('oneOf', 'allOf', 'if', 'then', 'else', 'dependentSchemas', 'not'):
            assert forbidden not in node, f'unsupported strict keyword {forbidden}'
        if '$ref' in node:
            assert list(node) == ['$ref'], f'non-standalone $ref: {node}'
        if 'enum' in node:
            assert isinstance(node['enum'], list) and len(node['enum']) > 0
        if node.get('type') == 'object':
            assert node.get('additionalProperties') is False
            props = node.get('properties', {})
            assert set(node.get('required', ())) == set(props)
            for prop in props.values():
                if isinstance(prop, dict):
                    assert 'default' not in prop
        for value in node.values():
            _assert_strict_provider_schema(value)
    elif isinstance(node, list):
        for value in node:
            _assert_strict_provider_schema(value)


def _count_enums(node: object) -> int:
    if isinstance(node, dict):
        own = len(node['enum']) if isinstance(node.get('enum'), list) else 0
        return own + sum(_count_enums(v) for v in node.values())
    if isinstance(node, list):
        return sum(_count_enums(v) for v in node)
    return 0


def _sse_completed(name: str, payload: dict) -> str:
    event = {
        'type': 'response.completed',
        'response': {
            'status': 'completed',
            'output': [{
                'type': 'function_call',
                'name': name,
                'arguments': json.dumps(payload),
                'status': 'completed',
            }],
        },
    }
    return f"event: response.completed\r\ndata: {json.dumps(event)}\r\n\r\n"


def test_non_contiguous_frames_allow_only_strictly_ordered_displayed_pairs():
    frames = [100, 715, 731, 850]
    clip = _clip(frames, loss_frames=[731, 850])
    schema = Assessment.model_json_schema()
    evidence_constraints(set(frames), clip, controls=['mouse_right'], move_ids=[90])(schema)
    _assert_strict_provider_schema(schema)

    validator = Draft202012Validator(schema)
    expected_all = {(a, b) for a in frames for b in frames if a < b}
    expected_designs = {(100, 731), (715, 731), (100, 850), (715, 850), (731, 850)}
    assert _allowed_pairs(schema['$defs']['Encounter'], 'first', 'last') == expected_all
    assert _allowed_pairs(schema['$defs']['Strike'], 'windup', 'contact') == expected_all
    assert _allowed_pairs(schema['$defs']['Design'], 'example', 'contact') == expected_designs

    # Every valid combination passes both schema and Pydantic validation.
    for first, last in sorted(expected_all):
        payload = _assessment_payload(
            evidence_frame=731,
            encounters=[_encounter(first, last)],
            strikes=[_strike(first, last)],
        )
        assert validator.is_valid(payload)
        parsed = Assessment.model_validate(payload)
        parsed.check(set(frames), set(), clip=clip)

    for example, contact in sorted(expected_designs):
        payload = _assessment_payload(evidence_frame=contact, designs=[_design(example, contact)])
        assert validator.is_valid(payload)
        Assessment.model_validate(payload).check(set(frames), set(), clip=clip)

    # Equal (session 24439e67478c4ee6a7d356b85ecc394b: 731==731), reversed, and undisplayed intermediate frames fail schema.
    for bad_first, bad_last in [(731, 731), (715, 715), (731, 715), (850, 100), (715, 720), (720, 731)]:
        assert not validator.is_valid(_assessment_payload(evidence_frame=731, encounters=[_encounter(bad_first, bad_last)]))
        assert not validator.is_valid(_assessment_payload(evidence_frame=731, strikes=[_strike(bad_first, bad_last)]))

    # Design rejects equal, reversed, non-loss contact (715), and undisplayed frames.
    for bad_example, bad_contact in [(731, 731), (850, 731), (100, 715), (720, 731)]:
        assert not validator.is_valid(_assessment_payload(evidence_frame=731, designs=[_design(bad_example, bad_contact)]))


def test_single_frame_and_boundary_loss_cases_forbid_pair_items_without_empty_enums():
    single_clip = _clip([731], loss_frames=[731])
    for model in (Assessment, IncidentReview):
        schema = model.model_json_schema()
        evidence_constraints({731}, single_clip)(schema)
        _assert_strict_provider_schema(schema)
        assert schema['properties']['evidence_frame']['enum'] == [731]
        assert schema['properties']['designs']['maxItems'] == 0
        assert schema['properties']['strikes']['maxItems'] == 0
        if model is Assessment:
            assert schema['properties']['encounters']['maxItems'] == 0
            validator = Draft202012Validator(schema)
            assert validator.is_valid(_assessment_payload(evidence_frame=731))
            assert not validator.is_valid(_assessment_payload(evidence_frame=731, encounters=[_encounter(731, 731)]))
            assert not validator.is_valid(_assessment_payload(evidence_frame=731, designs=[_design(731, 731)]))
            assert not validator.is_valid(_assessment_payload(evidence_frame=731, strikes=[_strike(731, 731)]))

    # Loss only on the earliest displayed frame leaves no valid example < contact.
    earliest_loss_clip = _clip([4, 9, 12], loss_frames=[4])
    earliest_schema = Assessment.model_json_schema()
    evidence_constraints({4, 9, 12}, earliest_loss_clip)(earliest_schema)
    _assert_strict_provider_schema(earliest_schema)
    assert earliest_schema['properties']['designs']['maxItems'] == 0
    assert not Draft202012Validator(earliest_schema).is_valid(
        _assessment_payload(evidence_frame=4, designs=[_design(4, 4)])
    )

    # Two-frame filmstrip stays a plain object (single box, no anyOf overhead).
    two_frame_schema = Assessment.model_json_schema()
    evidence_constraints({4, 9}, _clip([4, 9]))(two_frame_schema)
    _assert_strict_provider_schema(two_frame_schema)
    assert 'anyOf' not in two_frame_schema['$defs']['Encounter']
    assert two_frame_schema['$defs']['Encounter']['properties']['first']['enum'] == [4]
    assert two_frame_schema['$defs']['Encounter']['properties']['last']['enum'] == [9]
    assert 'anyOf' not in two_frame_schema['$defs']['Design']
    assert 'anyOf' not in two_frame_schema['$defs']['Strike']


def test_schema_avoids_quadratic_enum_explosion_and_stays_strict_at_max_frames():
    frames = [100 + i * 19 for i in range(18)]
    clip = _clip(frames)
    schema = Assessment.model_json_schema()
    evidence_constraints(set(frames), clip, controls=['w', 'a', 's', 'd', 'mouse_right'], move_ids=[1, 2, 3])(schema)
    _assert_strict_provider_schema(schema)

    boxes = ordered_frame_boxes(frames, frames)
    assert len(boxes) == len(frames) - 1
    assert sum(len(s) + len(e) for s, e in boxes) < len(frames) * (len(frames) - 1) // 2
    assert _count_enums(schema) < 500
    assert len(json.dumps(schema, separators=(',', ':'))) < 32000


@pytest.mark.parametrize('api_style', ['responses', 'chat_completions'])
def test_actual_wire_request_carries_ordered_evidence_schema_for_strict_and_chat_providers(monkeypatch, api_style):
    frames = [100, 715, 731, 850]
    clip = _clip(frames, loss_frames=[731])
    sent_bodies: list[dict] = []

    monkeypatch.setattr(
        'src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
        lambda _: SimpleNamespace(base_url='https://example.invalid/v1', headers={'Authorization': 'Bearer test'}),
    )
    provider_cfg = {'apiStyle': 'chat_completions'} if api_style == 'chat_completions' else {}
    client = OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config=provider_cfg)
    valid_reply = _assessment_payload(
        evidence_frame=731,
        encounters=[_encounter(715, 731)],
        designs=[_design(715, 731)],
        strikes=[_strike(715, 731)],
    )

    def fake_request(self, **kwargs):
        sent_bodies.append(json.loads(kwargs['body'].decode('utf-8')))
        if api_style == 'chat_completions':
            body = json.dumps({
                'choices': [{
                    'message': {
                        'tool_calls': [{
                            'type': 'function',
                            'function': {'name': 'debrief_episode', 'arguments': json.dumps(valid_reply)},
                        }],
                    },
                }],
            })
        else:
            body = _sse_completed('debrief_episode', valid_reply)
        return CurlResponse(body=body, status_code=200)

    monkeypatch.setattr(CurlHttpTransport, 'request', fake_request)
    result = review_episode(client, clip, {'goal': 'defeat boss'}, {}, Event(), controls=['mouse_right'], move_ids=[90])

    assert len(sent_bodies) == 1
    assert result.encounters[0].first == 715 and result.encounters[0].last == 731
    if api_style == 'chat_completions':
        params = sent_bodies[0]['tools'][0]['function']['parameters']
    else:
        assert sent_bodies[0]['tools'][0]['strict'] is True
        params = sent_bodies[0]['tools'][0]['parameters']
    _assert_strict_provider_schema(params)
    validator = Draft202012Validator(params)
    assert validator.is_valid(valid_reply)
    assert not validator.is_valid(_assessment_payload(evidence_frame=731, encounters=[_encounter(731, 731)]))
    assert not validator.is_valid(_assessment_payload(evidence_frame=731, encounters=[_encounter(731, 715)]))
    assert not validator.is_valid(_assessment_payload(evidence_frame=731, encounters=[_encounter(715, 720)]))


@pytest.mark.parametrize('bad_payload_kind', [
    'encounter_equal',
    'encounter_reversed',
    'encounter_undisplayed',
    'design_equal',
    'design_non_loss_contact',
    'strike_equal',
    'strike_undisplayed',
])
def test_non_strict_invalid_responses_fail_visibly_without_guessing_tampering_or_dropping(bad_payload_kind):
    frames = [100, 715, 731, 850]
    clip = _clip(frames, loss_frames=[731])
    bad_payloads = {
        'encounter_equal': _assessment_payload(evidence_frame=731, encounters=[_encounter(731, 731)]),
        'encounter_reversed': _assessment_payload(evidence_frame=731, encounters=[_encounter(731, 715)]),
        'encounter_undisplayed': _assessment_payload(evidence_frame=731, encounters=[_encounter(715, 730)]),
        'design_equal': _assessment_payload(evidence_frame=731, designs=[_design(731, 731)]),
        'design_non_loss_contact': _assessment_payload(evidence_frame=731, designs=[_design(100, 715)]),
        'strike_equal': _assessment_payload(evidence_frame=731, strikes=[_strike(731, 731)]),
        'strike_undisplayed': _assessment_payload(evidence_frame=731, strikes=[_strike(715, 730)]),
    }
    bad_json = json.dumps(bad_payloads[bad_payload_kind])
    prompts: list[str] = []

    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)

    def always_bad(*, instructions, tool, prompt_text, images, cancel):
        prompts.append(prompt_text)
        return bad_json

    client._request_function = always_bad
    expected_exc = ValidationError if bad_payload_kind in {'encounter_equal', 'encounter_reversed', 'design_equal'} else ValueError

    with pytest.raises(expected_exc) as exc_info:
        review_episode(client, clip, {'goal': 'defeat boss'}, {}, Event(), controls=['mouse_right'], move_ids=[90])

    assert len(prompts) == 4
    # Never guess a nearest displayed frame in error feedback.
    assert 'nearest valid' not in str(exc_info.value)
    assert all('nearest valid' not in p for p in prompts[1:])
    if bad_payload_kind == 'encounter_equal':
        assert 'got first=731, last=731; MUST satisfy first < last' in prompts[1]
        assert 'Every encounters[] item MUST have first < last' in prompts[1]
        assert 'set "encounters": []' not in prompts[2]
        assert 'keeping valid entries' in prompts[2]
    elif bad_payload_kind == 'design_equal':
        assert 'example < contact' in prompts[1]
        assert 'set "designs": []' not in prompts[2]
        assert 'keeping valid entries' in prompts[2]
    elif bad_payload_kind == 'strike_equal':
        assert 'windup < contact' in prompts[1]
        assert 'set "strikes": []' not in prompts[2]


def test_incident_review_strictly_rejects_non_ordered_or_undisplayed_strikes_and_non_loss_designs():
    frames = [100, 715, 731]
    clip = _clip(frames, loss_frames=[731])
    bad_strike_reply = json.dumps(dict(
        state='danger',
        evidence_frame=731,
        evidence='boss hit landed',
        response_effect='late guard',
        next_test='press earlier',
        verify='no damage',
        false_alarms=[],
        strikes=[_strike(731, 715)],
        designs=[],
        hook_proposals=[],
        counter_proposals=[],
    ))
    seen_tools: list[dict] = []
    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)

    def always_bad(*, instructions, tool, prompt_text, images, cancel):
        seen_tools.append(tool)
        return bad_strike_reply

    client._request_function = always_bad
    with pytest.raises(ValueError, match='windup < contact'):
        analyze(client, clip, {'controls': ['mouse_right']}, Event())

    assert len(seen_tools) == 4
    _assert_strict_provider_schema(seen_tools[0]['parameters'])
    assert _allowed_pairs(seen_tools[0]['parameters']['$defs']['Strike'], 'windup', 'contact') == {
        (100, 715), (100, 731), (715, 731)
    }
    assert seen_tools[0]['parameters']['$defs']['Design']['properties']['example']['enum'] == [100, 715]
    assert seen_tools[0]['parameters']['$defs']['Design']['properties']['contact']['enum'] == [731]


def test_boundary_cases_unshown_loss_mixed_earliest_loss_empty_frames_and_retry_recovery():
    # Empty displayed frames raises loudly instead of emitting invalid empty enums.
    with pytest.raises(ValueError, match='At least one displayed frame'):
        evidence_constraints(set(), _clip([10]))

    # Losses at both earliest frame (4) and later frame (12): frame 4 cannot be a design contact.
    mixed_clip = _clip([4, 9, 12], loss_frames=[4, 12])
    mixed_schema = Assessment.model_json_schema()
    evidence_constraints({4, 9, 12}, mixed_clip)(mixed_schema)
    _assert_strict_provider_schema(mixed_schema)
    assert 'anyOf' not in mixed_schema['$defs']['Design']
    assert mixed_schema['$defs']['Design']['properties']['example']['enum'] == [4, 9]
    assert mixed_schema['$defs']['Design']['properties']['contact']['enum'] == [12]

    # Loss only on an undisplayed frame disables designs in schema AND local validation rejects designs.
    unshown_loss_clip = _clip([4, 9, 12, 15], loss_frames=[15])
    unshown_schema = Assessment.model_json_schema()
    evidence_constraints({4, 9, 12}, unshown_loss_clip)(unshown_schema)
    _assert_strict_provider_schema(unshown_schema)
    assert unshown_schema['properties']['designs']['maxItems'] == 0
    with pytest.raises(ValueError, match='no discrete loss frame is displayed'):
        Assessment.model_validate(_assessment_payload(evidence_frame=12, designs=[_design(4, 12)])).check(
            {4, 9, 12}, set(), clip=unshown_loss_clip
        )

    # Non-candidate false_alarms are rejected locally.
    with pytest.raises(ValueError, match='non-candidate false_alarms'):
        Assessment.model_validate(_assessment_payload(evidence_frame=12, false_alarms=[9])).check(
            {4, 9, 12}, set(), clip=mixed_clip
        )

    # Non-strict provider recovers when the model itself fixes first=731, last=731 on retry (no response tampering).
    frames = [100, 715, 731, 850]
    clip = _clip(frames, loss_frames=[731])
    prompts: list[str] = []
    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)

    def recover_on_second_call(*, instructions, tool, prompt_text, images, cancel):
        prompts.append(prompt_text)
        pair = (731, 731) if len(prompts) == 1 else (715, 731)
        return json.dumps(_assessment_payload(evidence_frame=731, encounters=[_encounter(*pair)]))

    client._request_function = recover_on_second_call
    recovered = review_episode(client, clip, {'goal': 'defeat boss'}, {}, Event(), controls=['mouse_right'], move_ids=[90])
    assert len(prompts) == 2
    assert recovered.encounters[0].first == 715 and recovered.encounters[0].last == 731
    assert 'got first=731, last=731; MUST satisfy first < last' in prompts[1]

