"""Independent offline regression tests for exact built-in type safety in goal verification diagnostics."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from pydantic import BaseModel, Field, ValidationError
import pytest

from src.computer_use.fast_actor.learning.goal_contracts import GoalAssessment, format_verification_error
from src.computer_use.fast_actor.learning.goal_error_format import MAX_VERIFICATION_ERROR_CHARS
from src.computer_use.fast_actor.learning.receipt import apply_learning_outcome, handoff
from src.computer_use.fast_actor.vision_response import VisualRequestError, VisualResponseError
from src.providers.curl_types import CurlTransportTimeout
from src.providers.openai_transport_errors import OpenAIHttpError
from tests.test_computer_use_goal_verification import (
    _JPEG_EPISODE_47,
    _make_actor,
    _make_campaign,
    _make_done_result,
    _make_episode,
    _make_sample,
    _post_release_obs,
)

_MARK = 'SYNTHETIC_SUBCLASS_MARKER_2D54E815'
_TIMEOUT = 'CurlTransportTimeout: transport timeout'
_SCHEMA_400 = 'VisualRequestError: provider rejected tool schema (invalid_tool_schema, HTTP 400)'


def _make_subclass_types(calls: list[str]):
    class Phase(str):
        def strip(self):
            calls.append('strip')
            return self

        def __format__(self, spec):
            calls.append('format')
            return _MARK * 60

    class Explode(str):
        def fail(self, *args, **kwargs):
            calls.append('override')
            raise RuntimeError(_MARK)

        strip = lower = __format__ = __hash__ = __eq__ = __bool__ = __len__ = fail

    class FakeLength(str):
        def __len__(self):
            calls.append('fake_length')
            return 818181

    class BrokenLength(str):
        def __len__(self):
            calls.append('broken_length')
            raise RuntimeError(_MARK)

    return Phase, Explode, FakeLength, BrokenLength


def _goal_string_too_long(cls) -> ValidationError:
    with pytest.raises(ValidationError) as exc_info:
        GoalAssessment.model_validate({
            'verdict': 'satisfied',
            'visible_facts': ['Target marker visible.'],
            'goal_alignment': cls('x' * 281),
            'missing_or_contradicting': '',
            'cited_sources': ['final_observation'],
        })
    assert exc_info.value.errors()[0]['type'] == 'string_too_long'
    return exc_info.value


def _run_verifier_exception(tmp_path: Path, exc: Exception):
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
    with patch('src.computer_use.fast_actor.learning.goal_verification.report_tool_progress',
               lambda ev, **kw: progress.append(ev['state'])):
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
    assert all(s['status'] == 'unverified' and s['goal_verification']['status'] == 'verification_failed' for s in surfaces)
    for surface in surfaces:
        assert _MARK not in json.dumps(surface)
    return labels[0]


def test_timeout_phase_and_reason_code_subclasses_never_leak_or_abort_goal_verification(tmp_path):
    calls: list[str] = []
    Phase, Explode, _, _ = _make_subclass_types(calls)

    explode_phase = CurlTransportTimeout(_MARK, phase='request')
    explode_phase.phase = Explode('upload')
    openai_explode = OpenAIHttpError(400, '{}')
    openai_explode.provider_code = Explode('invalid_function_parameters')

    cases = [
        (CurlTransportTimeout('ignored', phase=Phase('first_byte')), _TIMEOUT),
        (explode_phase, _TIMEOUT),
        (VisualResponseError(_MARK, reason_code=Explode('incomplete_tool_call')),
         'VisualResponseError: invalid tool response'),
        (VisualRequestError(_MARK, reason_code=Explode('invalid_tool_schema'), http_status=503),
         'VisualRequestError: provider request failed (HTTP 503)'),
        (VisualRequestError(_MARK, provider_code=Explode('invalid_function_parameters'), http_status=400),
         'VisualRequestError: provider request failed (HTTP 400)'),
        (VisualRequestError(_MARK, reason_code='invalid_tool_schema',
                            provider_code=Explode('invalid_function_parameters'), http_status=400), _SCHEMA_400),
        (VisualRequestError(_MARK, reason_code=Explode('invalid_tool_schema'),
                            provider_code=' INVALID_FUNCTION_PARAMETERS ', http_status=400), _SCHEMA_400),
        (openai_explode, 'OpenAIHttpError: provider request failed (HTTP 400)'),
        (CurlTransportTimeout(_MARK, phase='upload'), _TIMEOUT + ' (upload)'),
        (CurlTransportTimeout(_MARK, phase='first_byte'), _TIMEOUT + ' (first_byte)'),
        (CurlTransportTimeout(_MARK, phase='stream_idle'), _TIMEOUT + ' (stream_idle)'),
        (CurlTransportTimeout(_MARK, phase='request'), _TIMEOUT + ' (request)'),
    ]
    for exc, expected in cases:
        calls.clear()
        direct = format_verification_error(exc)
        assert direct == expected and not calls and len(direct) <= MAX_VERIFICATION_ERROR_CHARS
        e2e_label = _run_verifier_exception(tmp_path, exc)
        assert e2e_label == expected and not calls


def test_goal_assessment_length_subclasses_cannot_forge_or_break_receipts(tmp_path):
    calls: list[str] = []
    _, _, FakeLength, BrokenLength = _make_subclass_types(calls)

    for cls, expected in [
        (str, 'GoalAssessment validation failed: goal_alignment: string too long (281/280)'),
        (FakeLength, 'GoalAssessment validation failed: goal_alignment: string too long'),
        (BrokenLength, 'GoalAssessment validation failed: goal_alignment: string too long'),
    ]:
        exc = _goal_string_too_long(cls)
        calls.clear()
        direct = format_verification_error(exc)
        assert direct == expected and not calls and '818181' not in direct
        e2e_label = _run_verifier_exception(tmp_path, exc)
        assert e2e_label == expected and not calls and '818181' not in e2e_label

    # Exact container type check: list subclass with throwing __len__ never escapes too_long formatting.
    class BrokenList(list):
        def __len__(self):
            calls.append('broken_list_len')
            raise RuntimeError(_MARK)

    with pytest.raises(ValidationError) as list_exc:
        GoalAssessment.model_validate({
            'verdict': 'satisfied',
            'visible_facts': ['a', 'b', 'c', 'd', 'e', 'f', 'g'],
            'goal_alignment': 'Matches goal.',
            'missing_or_contradicting': '',
            'cited_sources': ['final_observation'],
        })
    # Verify normal list retains exact count while subclass input never triggers __len__.
    calls.clear()
    normal_list_err = format_verification_error(list_exc.value)
    assert 'visible_facts: list too long (7/6)' in normal_list_err

    from src.computer_use.fast_actor.learning.goal_schema_errors import _describe_pydantic_error
    bad_list = BrokenList(['a'] * 7)
    calls.clear()
    sub_desc = _describe_pydantic_error({'input': bad_list, 'ctx': {'max_length': 6}}, 'too_long')
    assert sub_desc == 'list too long' and not calls


def test_metaclass_container_subclasses_cannot_forge_length_or_break_receipts(tmp_path):
    calls: list[str] = []

    class RaisesMeta(type):
        def __eq__(cls, other):
            calls.append('meta_eq_raise')
            raise RuntimeError(_MARK)

        def __hash__(cls):
            calls.append('meta_hash_raise')
            raise RuntimeError(_MARK)

    class BrokenSet(set, metaclass=RaisesMeta):
        def __len__(self):
            calls.append('broken_set_len')
            raise RuntimeError(_MARK)

    class LiesMeta(type):
        def __eq__(cls, other):
            calls.append('meta_eq_lie')
            return True

        def __hash__(cls):
            calls.append('meta_hash_lie')
            return hash(set)

    class LyingSet(set, metaclass=LiesMeta):
        def __len__(self):
            calls.append('lying_set_len')
            return 818181

    class SetContract(BaseModel):
        tags: set[int] = Field(max_length=1)

    def _make_set_exc(value) -> ValidationError:
        with pytest.raises(ValidationError) as exc_info:
            SetContract.model_validate({'tags': value})
        assert exc_info.value.errors()[0]['type'] == 'too_long'
        return exc_info.value

    normal_set_exc = _make_set_exc({1, 2})
    broken_set_exc = _make_set_exc(BrokenSet({1, 2}))
    lying_set_exc = _make_set_exc(LyingSet({1, 2}))

    for exc, expected in [
        (normal_set_exc, 'validation failed: <unknown>: list too long (2/1)'),
        (broken_set_exc, 'validation failed: <unknown>: list too long'),
        (lying_set_exc, 'validation failed: <unknown>: list too long'),
    ]:
        calls.clear()
        direct = format_verification_error(exc)
        assert direct == expected and not calls and '818181' not in direct
        assert len(direct) <= MAX_VERIFICATION_ERROR_CHARS
        e2e_label = _run_verifier_exception(tmp_path, exc)
        assert e2e_label == expected and not calls and '818181' not in e2e_label

    # Verify loc type check also uses exact identity and never invokes metaclass __eq__/__hash__.
    class BrokenTuple(tuple, metaclass=RaisesMeta):
        pass

    from src.computer_use.fast_actor.learning.goal_schema_errors import _is_exact_builtin_sequence
    calls.clear()
    assert _is_exact_builtin_sequence(('goal_alignment',)) is True
    assert _is_exact_builtin_sequence(['goal_alignment']) is True
    assert _is_exact_builtin_sequence(BrokenTuple(('goal_alignment',))) is False
    assert not calls

    # Positive controls for built-in list (0/1, 7/6) and built-in str (0/1, 281/280).
    with pytest.raises(ValidationError) as short_list_exc:
        GoalAssessment.model_validate({
            'verdict': 'satisfied',
            'visible_facts': [],
            'goal_alignment': 'Matches goal.',
            'missing_or_contradicting': '',
            'cited_sources': ['final_observation'],
        })
    assert format_verification_error(short_list_exc.value) == (
        'GoalAssessment validation failed: visible_facts: list too short (0/1)'
    )

    with pytest.raises(ValidationError) as short_str_exc:
        GoalAssessment.model_validate({
            'verdict': 'satisfied',
            'visible_facts': ['Target marker visible.'],
            'goal_alignment': '',
            'missing_or_contradicting': '',
            'cited_sources': ['final_observation'],
        })
    assert format_verification_error(short_str_exc.value) == (
        'GoalAssessment validation failed: goal_alignment: string too short (0/1)'
    )


def test_validation_error_subclass_overrides_cannot_break_receipts(tmp_path):
    calls: list[str] = []

    class OverrideTitleError(ValidationError):
        @property
        def title(self):
            calls.append('title')
            raise RuntimeError(_MARK)

    class OverrideErrorsError(ValidationError):
        def errors(self, *args, **kwargs):
            calls.append('errors')
            raise RuntimeError(_MARK)

    class OverrideErrorCountError(ValidationError):
        def error_count(self):
            calls.append('error_count')
            raise RuntimeError(_MARK)

    line_errors = [{'loc': ('goal_alignment',), 'type': 'missing', 'input': {}}]
    expected_missing = 'GoalAssessment validation failed: goal_alignment: required field missing'

    for cls in (ValidationError, OverrideTitleError, OverrideErrorsError, OverrideErrorCountError):
        exc = cls.from_exception_data('GoalAssessment', line_errors)
        calls.clear()
        direct = format_verification_error(exc)
        assert direct == expected_missing and not calls and len(direct) <= MAX_VERIFICATION_ERROR_CHARS
        e2e_label = _run_verifier_exception(tmp_path, exc)
        assert e2e_label == expected_missing and not calls

    # Positive controls: HTTP 503 and HTTP 400 invalid_tool_schema remain intact.
    for exc, expected in [
        (VisualRequestError(_MARK, http_status=503), 'VisualRequestError: provider request failed (HTTP 503)'),
        (VisualRequestError(_MARK, reason_code='invalid_tool_schema', http_status=400), _SCHEMA_400),
    ]:
        assert format_verification_error(exc) == expected
        assert _run_verifier_exception(tmp_path, exc) == expected
