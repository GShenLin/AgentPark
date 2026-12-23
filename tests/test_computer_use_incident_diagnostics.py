"""Offline regressions for incident review schema-validation and evidence-check diagnostics."""
from __future__ import annotations

from collections import Counter
import json
import sys
from threading import Condition, Event
from types import SimpleNamespace

import pytest
from pydantic import BaseModel, ValidationError, model_validator
from pydantic_core import PydanticCustomError

from src.computer_use.fast_actor.learning import evidence_schema, incident_diagnostics, incident_review, replay
from src.computer_use.fast_actor.learning.field_trials import DetectorBank
from src.computer_use.fast_actor.learning.incident_review import IncidentLearner, IncidentReview
from src.computer_use.fast_actor.learning.incident_schema_issues import (
    MAX_DIAGNOSTIC_ISSUES,
    extract_validation_issues,
    sanitize_schema_loc,
)
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from tests.test_computer_use_incident_learning import BAR, SIZE, sample
from tests.test_computer_use_strike_false_alarm_conflict import _incident_json, _r158_clip, _strike_dict

SECRET = 'DO_NOT_PUBLISH_9f3c_sk-secret-token'
BOX = {'left': 10, 'top': 10, 'right': 50, 'bottom': 50}


def valid_incident_payload(frame: int) -> dict:
    return dict(
        state='unclear', evidence_frame=frame, evidence='measured drop visible',
        response_effect='no press dispatched', next_test='compare windup timing',
        verify='check bar change', designs=[], hook_proposals=[], counter_proposals=[],
        strikes=[], false_alarms=[],
    )


def make_design(example: int, contact: int, *, subject: str = 'arc', box: dict | None = None) -> dict:
    return dict(
        subject=subject, method='pose', example=example, contact=contact,
        object_box=BOX if box is None else box, search=None, hue=None, prediction='hit',
    )


def make_strike(windup: int, contact: int, *, move: int | None = None) -> dict:
    return dict(
        move=move, name='swing', windup=windup, box=BOX, contact=contact,
        outcome='hit', evidence='visible swing', clear=True,
    )


def make_offline_client(responder):
    calls: list[int] = []

    class OfflineClient:
        structured_review = OpenAIResponsesFastVisionClient.structured_review
        closed = False
        _payload: dict | None = None

        def close(self):
            self.closed = True

        def _request_function(self, *, instructions, tool, prompt_text, images, cancel):
            assert tool['name'] == 'review_incident' and images
            if self._payload is None:
                self._payload = json.loads(prompt_text)
            frames = self._payload['displayed_frame_ids']
            attempt = len(calls)
            calls.append(attempt)
            return responder(attempt, frames, self._payload)

    return OfflineClient(), calls


def run_incident_worker(factory, *, bank: DetectorBank | None = None, clip=None):
    episode = Episode(SIZE, BAR, (), frozenset(), ['w', 'space'])
    if clip is not None:
        episode.incidents.ready.append(clip)
    else:
        sample(episode)
    worker = IncidentLearner(factory, Event(), 'evaluate')
    initial_bank = bank if bank is not None else DetectorBank()
    assert worker.consult(episode, Condition(), initial_bank, 3, {}) is initial_bank
    worker._thread.join(5)
    assert not worker._thread.is_alive()
    event, = worker.close()
    return worker, episode, initial_bank, event


def test_schema_validation_distinguishes_missing_length_extra_and_redacts_secrets():
    def run_case(mutator):
        def responder(_attempt, frames, _payload):
            data = valid_incident_payload(frames[-1])
            mutator(data, frames)
            return json.dumps(data)

        client, calls = make_offline_client(responder)
        worker, episode, _bank, event = run_incident_worker(lambda: client)
        assert client.closed and len(calls) == 4
        assert event['status'] == 'failed' and event['error'] == 'ValidationError'
        assert 'lesson' not in event and worker.ready is None and episode.learned_through == -1
        assert SECRET not in json.dumps(event)
        return event

    assert run_case(lambda d, _f: d.pop('verify'))['failure'] == {
        'stage': 'schema_validation', 'kind': 'validation_error', 'error_type': 'ValidationError',
        'error_count': 1, 'issues': [{'path': 'verify', 'type': 'missing'}],
    }
    assert run_case(lambda d, _f: d.__setitem__('evidence', SECRET * 10))['failure'] == {
        'stage': 'schema_validation', 'kind': 'validation_error', 'error_type': 'ValidationError',
        'error_count': 1, 'issues': [{'path': 'evidence', 'type': 'string_too_long'}],
    }
    assert run_case(lambda d, _f: d.__setitem__(SECRET, SECRET))['failure'] == {
        'stage': 'schema_validation', 'kind': 'validation_error', 'error_type': 'ValidationError',
        'error_count': 1, 'issues': [{'path': '<unknown>', 'type': 'extra_forbidden'}],
    }


def test_schema_validation_nested_paths_custom_pydantic_type_and_bursts():
    def responder(_attempt, frames, _payload):
        data = valid_incident_payload(frames[-1])
        data['designs'] = [
            make_design(frames[-1], frames[0], subject='arc'),
            make_design(frames[0], frames[-1], subject='arc2', box={**BOX, SECRET: SECRET}),
        ]
        data['counter_proposals'] = [dict(
            move_id=1, beats=[dict(control='space', companion='space', at_ms=0)],
            earliest_ms=300, latest_ms=100, reason='parry',
        )]
        data['hook_proposals'] = [dict(
            action='add', reason='cue', hue=10,
            region=dict(x=-1, y=0, width=4, height=20), threshold=0.2, control='space',
        )]
        return json.dumps(data)

    client, calls = make_offline_client(responder)
    worker, _ep, _bank, event = run_incident_worker(lambda: client)
    assert len(calls) == 4 and worker.ready is None and SECRET not in json.dumps(event)
    issues = event['failure']['issues']
    assert {'path': 'designs[0]', 'type': 'value_error', 'reason': 'example_not_before_contact'} in issues
    assert {'path': 'designs[1].object_box.<unknown>', 'type': 'extra_forbidden'} in issues
    assert {'path': 'counter_proposals[0].beats[0]', 'type': 'value_error', 'reason': 'incompatible_counter_chord'} in issues
    assert {'path': 'hook_proposals[0].region.x', 'type': 'greater_than_equal'} in issues

    # Custom Pydantic error type names must be rejected to closed-set 'unknown_error'.
    schema = IncidentReview.model_json_schema()
    custom_exc = ValidationError.from_exception_data(
        'IncidentReview',
        [dict(type=PydanticCustomError('custom_secret_type_99', 'untrusted'), loc=('verify',), input=SECRET)],
    )
    custom_issues, count, truncated = extract_validation_issues(custom_exc, schema)
    assert (custom_issues, count, truncated) == ([{'path': 'verify', 'type': 'unknown_error'}], 1, False)
    assert 'custom_secret_type_99' not in json.dumps(custom_issues) and SECRET not in json.dumps(custom_issues)

    # Bursts stay capped and duplicate unknown keys never crowd out real missing fields.
    burst = valid_incident_payload(10)
    burst.pop('verify')
    for idx in range(30):
        burst[f'{SECRET}_{idx}'] = SECRET
    burst['designs'] = [make_design(1, 2, box={**BOX, 'left': -1}) for _ in range(12)]
    with pytest.raises(ValidationError) as exc_info:
        IncidentReview.model_validate_json(json.dumps(burst))
    b_issues, b_count, b_trunc = extract_validation_issues(exc_info.value, schema)
    assert b_count >= 43 and b_trunc is True and len(b_issues) == MAX_DIAGNOSTIC_ISSUES
    assert {'path': 'verify', 'type': 'missing'} in b_issues and {'path': '<unknown>', 'type': 'extra_forbidden'} in b_issues

    class SecretValidatorModel(BaseModel):
        evidence: str
        @model_validator(mode='after')
        def fail_secret(self):
            raise ValueError(f'untrusted {SECRET}')

    with pytest.raises(ValidationError) as val_exc:
        SecretValidatorModel.model_validate({'evidence': 'ok'})
    v_issues, _, _ = extract_validation_issues(val_exc.value, schema)
    assert v_issues == [{'path': '<root>', 'type': 'value_error'}] and SECRET not in json.dumps(v_issues)
    assert sanitize_schema_loc(schema, (SECRET, 'verify')) == '<unknown>'
    assert sanitize_schema_loc(schema, ('designs', True, 'hue')) == 'designs.<unknown>'
    assert sanitize_schema_loc(schema, ('designs', -1, 'hue')) == 'designs.<unknown>'


@pytest.mark.parametrize(
    ('case_name', 'mutator', 'expected_issue'),
    [
        ('undisplayed_evidence_frame', lambda d, _f: d.__setitem__('evidence_frame', 999999),
         {'path': 'evidence_frame', 'type': 'undisplayed_frame'}),
        ('undisplayed_design_example', lambda d, _f: d.__setitem__('designs', [make_design(999998, 999999)]),
         {'path': 'designs[0].example', 'type': 'undisplayed_frame'}),
        ('non_ordered_strike', lambda d, f: d.__setitem__('strikes', [make_strike(f[-1], f[0])]),
         {'path': 'strikes[0]', 'type': 'non_ordered_strike'}),
        ('non_candidate_false_alarm', lambda d, f: d.__setitem__('false_alarms', [f[-1]]),
         {'path': 'false_alarms[0]', 'type': 'non_candidate_false_alarm'}),
        ('non_loss_design_contact', lambda d, f: d.__setitem__('designs', [make_design(f[0], f[-1])]),
         {'path': 'designs[0].contact', 'type': 'non_loss_design_contact'}),
    ],
)
def test_evidence_check_rejections_identify_exact_stage_and_path(case_name, mutator, expected_issue):
    def responder(_attempt, frames, _payload):
        data = valid_incident_payload(frames[-1])
        mutator(data, frames)
        return json.dumps(data)

    client, calls = make_offline_client(responder)
    worker, episode, _bank, event = run_incident_worker(lambda: client)
    assert len(calls) == 4 and worker.ready is None and episode.learned_through == -1
    assert event['status'] == 'failed' and event['error'] == 'ValueError' and 'lesson' not in event
    assert event['failure']['stage'] == 'evidence_check', case_name
    assert event['failure']['kind'] == 'evidence_rejected', case_name
    assert expected_issue in event['failure']['issues'] and '999999' not in json.dumps(event)


def test_evidence_conflict_no_duplicate_work_and_internal_fingerprint_fault_not_misclassified(monkeypatch):
    clip, _, forecast, _ = _r158_clip()
    counts = Counter()
    orig_fp, orig_conflict = replay.fingerprint, evidence_schema.strike_false_alarm_conflicts

    def tracked_fp(c):
        counts['digests'] += 1
        return orig_fp(c)

    def tracked_conflict(*args, **kwargs):
        counts['conflicts'] += 1
        return orig_conflict(*args, **kwargs)

    monkeypatch.setattr(replay, 'fingerprint', tracked_fp)
    monkeypatch.setattr(evidence_schema, 'strike_false_alarm_conflicts', tracked_conflict)
    client, calls = make_offline_client(
        lambda _a, _f, _p: _incident_json(2237, strikes=[_strike_dict(83, 2180, 2231)], false_alarms=[forecast.frame])
    )
    _w, _ep, _b, event = run_incident_worker(lambda: client, clip=clip)
    assert len(calls) == 4 and counts['digests'] == 4 and counts['conflicts'] == 4
    assert event['status'] == 'failed' and event['error'] == 'ValueError'
    assert event['failure']['stage'] == 'evidence_check' and event['failure']['kind'] == 'evidence_rejected'
    assert {'path': 'strikes[0]', 'type': 'strike_false_alarm_conflict'} in event['failure']['issues']

    # If the 4th check raises ValueError inside fingerprint before conflict comparison, do NOT misreport conflict.
    clip2, _, forecast2, _ = _r158_clip()
    client2, calls2 = make_offline_client(
        lambda _a, _f, _p: _incident_json(2237, strikes=[_strike_dict(83, 2180, 2231)], false_alarms=[forecast2.frame])
    )

    def fault_on_4th(c):
        if len(calls2) == 4 and sys._getframe(1).f_code is evidence_schema.check_review_evidence.__code__:
            raise ValueError(SECRET)
        return orig_fp(c)

    monkeypatch.setattr(replay, 'fingerprint', fault_on_4th)
    _w2, _ep2, _b2, event2 = run_incident_worker(lambda: client2, clip=clip2)
    assert len(calls2) == 4 and SECRET not in json.dumps(event2)
    assert event2['status'] == 'failed' and event2['error'] == 'ValueError'
    assert event2['failure'] == {'stage': 'evidence_check', 'kind': 'unexpected_error', 'error_type': 'ValueError'}


@pytest.mark.parametrize(
    ('fault_target', 'payload_mutator'),
    [
        ('bound_issues', lambda d: d.__setitem__('evidence_frame', 999999)),
        ('bound_issues', lambda d: d.__setitem__('false_alarms', [999999])),
        ('record_callback', lambda d: d.__setitem__('evidence_frame', 999999)),
        ('record_callback', lambda d: d.__setitem__('false_alarms', [999999])),
    ],
)
def test_rejection_recording_and_bounding_faults_preserve_four_retries_and_value_error(
    monkeypatch, fault_target, payload_mutator
):
    if fault_target == 'bound_issues':
        monkeypatch.setattr(
            incident_diagnostics, 'bound_issues',
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError(SECRET)),
        )
    else:
        monkeypatch.setattr(
            incident_diagnostics.IncidentFailureTracker, 'record_proven_evidence_rejection',
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError(SECRET)),
        )

    def responder(_attempt, frames, _payload):
        data = valid_incident_payload(frames[-1])
        payload_mutator(data)
        return json.dumps(data)

    client, calls = make_offline_client(responder)
    worker, ep, _b, event = run_incident_worker(lambda: client)
    assert len(calls) == 4 and worker.ready is None and ep.learned_through == -1 and SECRET not in json.dumps(event)
    assert event['status'] == 'failed' and event['error'] == 'ValueError'
    assert event['failure'] == {
        'stage': 'evidence_check', 'kind': 'evidence_rejected',
        'error_type': 'ValueError', 'diagnostic_error': 'RuntimeError',
    }


def test_valid_dedupes_check_while_catching_skipped_replaced_mutated_and_internal_check_faults(monkeypatch):
    # Valid single result must run IncidentReview.check exactly once.
    check_calls = 0
    orig_check = IncidentReview.check

    def counted_check(self, *args, **kwargs):
        nonlocal check_calls
        check_calls += 1
        return orig_check(self, *args, **kwargs)

    monkeypatch.setattr(IncidentReview, 'check', counted_check)
    ok_client, ok_calls = make_offline_client(lambda _a, frames, _p: json.dumps(valid_incident_payload(frames[-1])))
    _w, _ep, _b, ok_event = run_incident_worker(lambda: ok_client)
    assert len(ok_calls) == 1 and check_calls == 1 and ok_event['status'] == 'undelivered'
    monkeypatch.undo()

    # Skipped callback, replaced return object, and mutated list on same object must all still be rejected.
    for variant in ('without_callback', 'different_result', 'mutated_result'):
        class TamperClient:
            closed = False
            def close(self): self.closed = True
            def structured_review(self, _name, model, *args, **kwargs):
                frame = json.loads(kwargs['prompt_text'])['displayed_frame_ids'][-1]
                res = model.model_validate(valid_incident_payload(frame))
                if variant != 'without_callback':
                    kwargs['validate'](res)
                if variant in ('without_callback', 'different_result'):
                    return res.model_copy(update={'evidence_frame': 999999})
                res.false_alarms.append(999999)
                return res

        t_client = TamperClient()
        _wt, _ept, _bt, t_event = run_incident_worker(lambda: t_client)
        assert t_client.closed and t_event['status'] == 'failed' and t_event['error'] == 'ValueError', variant
        assert t_event['failure']['kind'] == 'evidence_rejected', variant

    # review_candidates ValueError must stay unexpected_error, never evidence_rejected.
    monkeypatch.setattr(incident_review, 'review_candidates', lambda _c: (_ for _ in ()).throw(ValueError(SECRET)))
    int_client, int_calls = make_offline_client(lambda _a, frames, _p: json.dumps(valid_incident_payload(frames[-1])))
    _wi, _epi, _bi, int_event = run_incident_worker(lambda: int_client)
    assert len(int_calls) == 4 and SECRET not in json.dumps(int_event)
    assert int_event['failure'] == {'stage': 'evidence_check', 'kind': 'unexpected_error', 'error_type': 'ValueError'}

    # Default check_review_evidence contract (on_rejection=None) remains intact for full-round callers.
    no_loss_clip = SimpleNamespace(losses=(SimpleNamespace(frame=99),), discrete_losses=(), forecasts=(), samples=())
    with pytest.raises(ValueError, match='no discrete loss frame'):
        evidence_schema.check_review_evidence(
            frames={5, 10}, designs=[IncidentReview.model_validate({**valid_incident_payload(10), 'designs': [make_design(5, 10)]}).designs[0]],
            clip=no_loss_clip, candidate_frames=set(),
        )
