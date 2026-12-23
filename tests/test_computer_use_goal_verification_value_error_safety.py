"""Independent offline regression tests for nested value_error safety in goal verification diagnostics."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from pydantic import BaseModel, ValidationError, model_validator
from pydantic_core import PydanticCustomError
import pytest

from src.computer_use.fast_actor.learning.goal_contracts import (
    GoalAssessment,
    GoalVerificationRecord,
    format_verification_error,
)
from src.computer_use.fast_actor.learning.goal_error_format import MAX_VERIFICATION_ERROR_CHARS
from src.computer_use.fast_actor.learning.receipt import apply_learning_outcome, handoff
from tests.test_computer_use_goal_verification import (
    _JPEG_EPISODE_47,
    _make_actor,
    _make_campaign,
    _make_done_result,
    _make_episode,
    _make_sample,
    _post_release_obs,
)

_MARK = 'SYNTHETIC_INNER_MARKER_ADAAB3F6'
_KNOWN = 'goal_alignment must be non-empty.'
_GENERIC = 'validation constraint failed'
_VALID_ASSESSMENT = {
    'verdict': 'satisfied',
    'visible_facts': ['Target marker visible.'],
    'goal_alignment': 'Matches the original goal.',
    'missing_or_contradicting': '',
    'cited_sources': ['final_observation'],
}


def _run_verifier_validation_error(tmp_path: Path, exc: ValidationError) -> str:
    progress: list[str] = []
    closed: list[bool] = []
    seen: list[str] = []

    class OfflineVerifier:
        def structured_review(self, name, *_args, **_kwargs):
            seen.append(name)
            raise exc

        def close(self):
            closed.append(True)

    actor = _make_actor(_make_episode([_make_sample(47, 2900, _JPEG_EPISODE_47)]))
    result = _make_done_result(summary='offline actor claim', final_observation=_post_release_obs())
    with patch(
        'src.computer_use.fast_actor.learning.goal_verification.report_tool_progress',
        lambda ev, **kw: progress.append(ev['state']),
    ):
        camp, _ = _make_campaign(tmp_path, goal='Verify final target state.')
        camp.complete(actor, result, {}, OfflineVerifier)
        row = camp.rounds[-1]
        payload = apply_learning_outcome(dict(result.to_tool_payload(), assistance={}, learning=camp.payload()))
        brief = handoff(dict(payload), tmp_path)
        detail = json.loads(Path(brief['detail_file']).read_text(encoding='utf-8'))

    assert seen == ['verify_goal_completion'] and closed == [True]
    assert progress == ['verifying_goal', 'goal_unverified']
    assert camp.stop == 'goal_verification_failed'
    surfaces = (row, payload, detail, brief)
    labels = [s['goal_verification']['error'] for s in surfaces]
    assert len(set(labels)) == 1
    assert all(
        s['status'] == 'unverified' and s['goal_verification']['status'] == 'verification_failed'
        for s in surfaces
    )
    for surface in surfaces:
        assert _MARK not in json.dumps(surface)
    assert len(labels[0]) <= MAX_VERIFICATION_ERROR_CHARS
    return labels[0]


def test_nested_value_error_rejects_untrusted_class_and_str_overrides(tmp_path):
    reads: list[str] = []

    class ExplodingClass:
        @property
        def __class__(self):
            reads.append('__class__')
            raise RuntimeError(_MARK)

    class ValidatorModel(BaseModel):
        item: int

        @model_validator(mode='after')
        def check_item(self):
            raise PydanticCustomError('value_error', 'opaque', {'error': ExplodingClass()})

    class ForgingValueError(ValueError):
        def __str__(self):
            reads.append('ValueError.__str__')
            return _KNOWN

    class ForgingArg:
        def __str__(self):
            reads.append('arg.__str__')
            return _KNOWN

    class ForgingStr(str):
        def __str__(self):
            reads.append('str.__str__')
            return _KNOWN

    def make_nested(error_obj) -> ValidationError:
        return ValidationError.from_exception_data(
            'GoalAssessment',
            [{'type': 'value_error', 'loc': (), 'input': {}, 'ctx': {'error': error_obj}}],
        )

    with pytest.raises(ValidationError) as model_exc_info:
        ValidatorModel.model_validate({'item': 1})

    cases = [
        (model_exc_info.value, f'validation failed: {_GENERIC}'),
        (make_nested(ExplodingClass()), f'GoalAssessment validation failed: {_GENERIC}'),
        (make_nested(ForgingValueError(_MARK)), f'GoalAssessment validation failed: {_GENERIC}'),
        (make_nested(ValueError(ForgingArg())), f'GoalAssessment validation failed: {_GENERIC}'),
        (make_nested(ValueError(ForgingStr(_MARK))), f'GoalAssessment validation failed: {_GENERIC}'),
        (make_nested(object()), f'GoalAssessment validation failed: {_GENERIC}'),
        (make_nested(ValueError(_MARK)), f'GoalAssessment validation failed: {_GENERIC}'),
        (make_nested(ValueError(_KNOWN, _MARK)), f'GoalAssessment validation failed: {_GENERIC}'),
        (make_nested(ValueError(_KNOWN)), 'GoalAssessment validation failed: goal_alignment must be non-empty'),
    ]

    for exc, expected in cases:
        reads.clear()
        ValidationError.errors(exc)
        library_reads = list(reads)
        reads.clear()

        direct = format_verification_error(exc)
        assert direct == expected and _MARK not in direct
        e2e_label = _run_verifier_validation_error(tmp_path, exc)
        assert e2e_label == expected
        # Application code performs zero additional __class__ or __str__ calls beyond Pydantic's own errors().
        assert reads == library_reads * 2


@pytest.mark.parametrize('field,bad_value,expected_reason', [
    ('goal_alignment', '   ', 'goal_alignment must be non-empty'),
    ('visible_facts', ['   '], 'visible_facts entries must be non-empty'),
    ('cited_sources', ['final_observation', 'final_observation'], 'cited_sources must not contain duplicates'),
    ('cited_sources', ['   '], 'cited_sources entries must be non-empty'),
    ('missing_or_contradicting', 'contradiction', 'satisfied verdict must leave missing_or_contradicting empty'),
    ('verdict', 'unknown', 'not_met/unknown verdict requires missing_or_contradicting'),
    ('verdict', 'not_met', 'not_met/unknown verdict requires missing_or_contradicting'),
])
def test_real_goal_assessment_value_errors_preserve_contract_diagnostics(
    tmp_path, field, bad_value, expected_reason,
):
    payload = {**_VALID_ASSESSMENT, field: bad_value}
    with pytest.raises(ValidationError) as exc_info:
        GoalAssessment.model_validate(payload)
    exc = exc_info.value
    expected = f'GoalAssessment validation failed: {expected_reason}'
    assert format_verification_error(exc) == expected
    assert _run_verifier_validation_error(tmp_path, exc) == expected


def test_context_dict_untrusted_str_subclass_keys_never_compare_or_forge(tmp_path):
    key_events: list[str] = []

    class BrokenKey(str):
        __hash__ = str.__hash__

        def __eq__(self, other):
            key_events.append(f'broken_eq:{other}')
            raise RuntimeError(_MARK)

    class AliasKey(str):
        def __new__(cls, target: str):
            obj = str.__new__(cls, 'unrelated')
            obj.target = target
            return obj

        def __hash__(self):
            key_events.append('alias_hash')
            return hash(self.target)

        def __eq__(self, other):
            key_events.append(f'alias_eq:{other}')
            return self.target == other

    class ValidatorWithBadCtxKey(BaseModel):
        item: int

        @model_validator(mode='after')
        def check_item(self):
            raise PydanticCustomError('value_error', 'opaque', {BrokenKey('error'): ValueError(_KNOWN)})

    def make_custom(kind: str, ctx: dict, field: str | None = 'goal_alignment', value='abc', *, title='GoalAssessment'):
        return ValidationError.from_exception_data(
            title,
            [{'type': PydanticCustomError(kind, 'opaque', ctx), 'loc': (field,) if field else (), 'input': value}],
        )

    with pytest.raises(ValidationError) as validator_exc:
        ValidatorWithBadCtxKey.model_validate({'item': 1})

    aligned = 'GoalAssessment validation failed: goal_alignment: '
    facts = 'GoalAssessment validation failed: visible_facts: '
    cases = [
        (validator_exc.value, f'validation failed: {_GENERIC}'),
        (make_custom('value_error', {BrokenKey('unrelated'): 0, 'error': ValueError(_KNOWN)}),
         f'{aligned}goal_alignment must be non-empty'),
        (make_custom('value_error', {'error': ValueError()}), f'{aligned}{_GENERIC}'),
        (make_custom('value_error', {'error': ValueError(_KNOWN.encode())}), f'{aligned}{_GENERIC}'),
        (make_custom('value_error', {'error': ValueError(_KNOWN)}), f'{aligned}goal_alignment must be non-empty'),
        (make_custom('too_short', {'min_length': 2, 'actual_length': 1}, 'visible_facts', ['x']),
         f'{facts}list too short (1/2)'),
    ]
    for key_cls in (BrokenKey, AliasKey):
        cases.extend([
            (make_custom('value_error', {key_cls('error'): ValueError(_KNOWN)}), f'{aligned}{_GENERIC}'),
            (make_custom('string_too_long', {key_cls('max_length'): 1}), f'{aligned}string too long'),
            (make_custom('string_too_short', {key_cls('min_length'): 5}), f'{aligned}string too short'),
            (make_custom('too_long', {key_cls('max_length'): 1, 'actual_length': 2}, 'visible_facts', ['x', 'y']),
             f'{facts}list too long'),
            (make_custom('too_short', {key_cls('min_length'): 2, 'actual_length': 1}, 'visible_facts', ['x']),
             f'{facts}list too short'),
            (make_custom('too_long', {'max_length': 1, key_cls('actual_length'): 404}, 'visible_facts', ['x', 'y']),
             f'{facts}list too long (2/1)'),
        ])

    for exc, expected in cases:
        key_events.clear()
        ValidationError.errors(exc)
        library_events = list(key_events)
        key_events.clear()

        direct = format_verification_error(exc)
        assert direct == expected and '404' not in direct and _MARK not in direct
        e2e_label = _run_verifier_validation_error(tmp_path, exc)
        assert e2e_label == expected and '404' not in e2e_label
        assert key_events == library_events * 2


@pytest.mark.parametrize('status', [
    'missing_evidence',
    'verification_failed',
    'verification_expired',
    'verification_cancelled',
    'skipped',
])
def test_real_unverified_goal_record_statuses_match_exact_contract_message(tmp_path, status):
    with pytest.raises(ValidationError) as exc_info:
        GoalVerificationRecord.model_validate({
            'status': status,
            'verified': False,
            'verdict': 'satisfied',
            'actor_reported_done': True,
        })
    expected = 'GoalVerificationRecord validation failed: unverified status requires verdict=unverified'
    assert format_verification_error(exc_info.value) == expected
    assert _run_verifier_validation_error(tmp_path, exc_info.value) == expected


@pytest.mark.parametrize('bad_status_fragment', [
    "'never_a_status'",
    '',
    "'verified'",
    'verification_failed',
])
def test_noncontract_status_validator_messages_fall_back_to_generic_constraint(tmp_path, bad_status_fragment):
    msg = f'status={bad_status_fragment} requires verdict="unverified".'
    exc = ValidationError.from_exception_data(
        'GoalVerificationRecord',
        [{'type': 'value_error', 'loc': (), 'input': {}, 'ctx': {'error': ValueError(msg)}}],
    )
    expected = f'GoalVerificationRecord validation failed: {_GENERIC}'
    assert format_verification_error(exc) == expected
    assert _run_verifier_validation_error(tmp_path, exc) == expected
