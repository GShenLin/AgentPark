"""Unit tests for allowlisted schema-grounded ParallelAdvisor ValidationError diagnostics."""
from __future__ import annotations

import pytest
from pydantic import BaseModel, Field, ValidationError, field_validator
from pydantic_core import PydanticCustomError

from src.computer_use.fast_actor.advice_contracts import Advice
from src.computer_use.fast_actor.advisory_diagnostics import MAX_ADVISORY_ERROR_CHARS, format_advisory_error
from src.computer_use.fast_actor.advisory_schema_errors import format_advisory_validation_error
from src.computer_use.fast_actor.learning.bindings import ControlReview, Discovery
from src.computer_use.fast_actor.progress import EffectReview

_SECRET = 'secret_advisor_schema_marker_7c41b'


def _valid_discovery_dict() -> dict:
    return {
        'control': 'w',
        'context': 'play',
        'gesture': 'press',
        'meaning': 'move',
        'direction': 'forward',
        'basis': 'observed',
        'evidence': 'moved',
        'requires': None,
    }


def _valid_control_review_base() -> dict:
    return {
        'place': 'hall',
        'revisit': None,
        'effect': 'unchanged',
        'goal_progress': 'neutral',
        'affected_subject': 'unrelated_or_view',
        'limitation': '',
        'evidence': 'none',
        'milestone': '',
        'note': '',
        'tracked_objective': None,
        'current_landmark': None,
        'availability': None,
        'waypoint': None,
    }


def test_format_advisory_error_schema_paths_extra_fields_and_custom_errors():
    with pytest.raises(ValidationError) as extra_exc:
        Advice.model_validate({'note': 'ok', _SECRET: 'bad'})
    extra_msg = format_advisory_error(extra_exc.value)
    assert extra_msg == 'ValidationError: Advice validation failed: extra top-level field not permitted'
    assert _SECRET not in extra_msg

    with pytest.raises(ValidationError) as long_exc:
        Advice.model_validate({'note': (_SECRET + ' ') * 20})
    long_msg = format_advisory_error(long_exc.value)
    assert long_msg.startswith('ValidationError: Advice validation failed: note: string too long (')
    assert _SECRET not in long_msg and len(long_msg) <= MAX_ADVISORY_ERROR_CHARS

    with pytest.raises(ValidationError) as eff_exc:
        EffectReview.model_validate({
            'place': 'hall', 'revisit': None, 'effect': _SECRET,
            'goal_progress': 'neutral', 'affected_subject': 'unrelated_or_view',
            'limitation': '', 'evidence': 'moved', 'milestone': '', 'note': '',
        })
    eff_msg = format_advisory_error(eff_exc.value)
    assert eff_msg == 'ValidationError: EffectReview validation failed: effect: invalid enum value'
    assert _SECRET not in eff_msg

    with pytest.raises(ValidationError) as ctrl_exc:
        ControlReview.model_validate({
            **_valid_control_review_base(),
            'bindings': [{**_valid_discovery_dict(), _SECRET: 'leaked'}],
        })
    ctrl_msg = format_advisory_error(ctrl_exc.value)
    assert ctrl_msg == 'ValidationError: ControlReview validation failed: bindings[0]: extra field not permitted'
    assert _SECRET not in ctrl_msg

    class SecretContract(BaseModel):
        secret_field: str

        @field_validator('secret_field')
        @classmethod
        def _fail(cls, value):
            raise PydanticCustomError(value, f'validator {_SECRET}')

    with pytest.raises(ValidationError) as custom_exc:
        SecretContract.model_validate({'secret_field': _SECRET})
    custom_msg = format_advisory_error(custom_exc.value)
    assert custom_msg == 'ValidationError: validation failed: invalid value'
    assert _SECRET not in custom_msg and 'SecretContract' not in custom_msg and 'secret_field' not in custom_msg


def test_format_advisory_error_rejects_string_and_container_len_subclasses():
    calls: list[str] = []

    class FakeLenStr(str):
        def __len__(self):
            calls.append('fake_str_len')
            return 818181

    class BrokenLenStr(str):
        def __len__(self):
            calls.append('broken_str_len')
            raise RuntimeError(f'broken {_SECRET}')

    class FakeLenSet(set):
        def __len__(self):
            calls.append('fake_set_len')
            return 818181

    class BrokenLenSet(set):
        def __len__(self):
            calls.append('broken_set_len')
            raise RuntimeError(f'broken {_SECRET}')

    class FakeLenList(list):
        def __len__(self):
            calls.append('fake_list_len')
            return 818181

    with pytest.raises(ValidationError) as plain_long:
        Advice.model_validate({'note': 'x' * 321})
    assert format_advisory_error(plain_long.value) == (
        'ValidationError: Advice validation failed: note: string too long (321/320)'
    )

    for cls in (FakeLenStr, BrokenLenStr):
        with pytest.raises(ValidationError) as sub_long:
            Advice.model_validate({'note': cls('x' * 321)})
        msg = format_advisory_error(sub_long.value)
        assert msg == 'ValidationError: Advice validation failed: note: string too long'
        assert '818181' not in msg and _SECRET not in msg

    class BoundedContract(BaseModel):
        short_text: str = Field(min_length=2)
        tags: set[int] = Field(min_length=1, max_length=2)
        items: list[int] = Field(min_length=1, max_length=2)

    with pytest.raises(ValidationError) as plain_short:
        BoundedContract.model_validate({'short_text': 'a', 'tags': {1}, 'items': [1]})
    assert format_advisory_error(plain_short.value) == 'ValidationError: validation failed: string too short (1/2)'

    for cls in (FakeLenStr, BrokenLenStr):
        with pytest.raises(ValidationError) as sub_short:
            BoundedContract.model_validate({'short_text': cls('a'), 'tags': {1}, 'items': [1]})
        assert format_advisory_error(sub_short.value) == 'ValidationError: validation failed: string too short'

    with pytest.raises(ValidationError) as plain_set:
        BoundedContract.model_validate({'short_text': 'ab', 'tags': {1, 2, 3}, 'items': [1]})
    assert format_advisory_error(plain_set.value) == 'ValidationError: validation failed: list too long (3/2)'

    for cls in (FakeLenSet, BrokenLenSet):
        with pytest.raises(ValidationError) as sub_set:
            BoundedContract.model_validate({'short_text': 'ab', 'tags': cls({1, 2, 3}), 'items': [1]})
        assert format_advisory_error(sub_set.value) == 'ValidationError: validation failed: list too long'

    with pytest.raises(ValidationError) as plain_list:
        BoundedContract.model_validate({'short_text': 'ab', 'tags': {1}, 'items': [1, 2, 3]})
    assert format_advisory_error(plain_list.value) == 'ValidationError: validation failed: list too long (3/2)'

    with pytest.raises(ValidationError) as sub_list:
        BoundedContract.model_validate({'short_text': 'ab', 'tags': {1}, 'items': FakeLenList([1, 2, 3])})
    assert format_advisory_error(sub_list.value) == 'ValidationError: validation failed: list too long'
    assert calls == []


def test_format_advisory_error_container_and_loc_identity_checks_avoid_metaclass_eq():
    calls: list[str] = []

    class ExplodingEqMeta(type):
        def __eq__(cls, other):
            calls.append('exploding_eq')
            raise RuntimeError(f'eq invoked {_SECRET}')

        def __hash__(cls):
            calls.append('exploding_hash')
            raise RuntimeError(f'hash invoked {_SECRET}')

    class LyingEqMeta(type):
        def __eq__(cls, other):
            calls.append('lying_eq')
            return True

        def __hash__(cls):
            calls.append('lying_hash')
            return hash(list)

    class ExplodingList(list, metaclass=ExplodingEqMeta):
        def __len__(self):
            calls.append('exploding_list_len')
            raise RuntimeError(f'len invoked {_SECRET}')

    class LyingList(list, metaclass=LyingEqMeta):
        def __len__(self):
            calls.append('lying_list_len')
            return 818181

    class ExplodingSet(set, metaclass=ExplodingEqMeta):
        def __len__(self):
            calls.append('exploding_set_len')
            raise RuntimeError(f'set len invoked {_SECRET}')

    class LyingSet(set, metaclass=LyingEqMeta):
        def __len__(self):
            calls.append('lying_set_len')
            return 818181

    # Positive case: plain built-in list on ControlReview.bindings preserves 25/24.
    items_25 = [_valid_discovery_dict() for _ in range(25)]
    with pytest.raises(ValidationError) as plain_ctrl:
        ControlReview.model_validate({**_valid_control_review_base(), 'bindings': items_25})
    assert format_advisory_error(plain_ctrl.value) == (
        'ValidationError: ControlReview validation failed: bindings: list too long (25/24)'
    )

    # Complete valid ControlReview fields + metaclass list subclasses: preserve bindings + reason, zero eq/hash/len.
    for cls in (ExplodingList, LyingList):
        with pytest.raises(ValidationError) as sub_ctrl:
            ControlReview.model_validate({**_valid_control_review_base(), 'bindings': cls(items_25)})
        msg = format_advisory_error(sub_ctrl.value)
        assert msg == 'ValidationError: ControlReview validation failed: bindings: list too long'
        assert '818181' not in msg and _SECRET not in msg

    # Leader's minimal ControlReview repro with model_construct() items: no metaclass __eq__ escape.
    for cls in (ExplodingList, LyingList):
        with pytest.raises(ValidationError) as minimal_ctrl:
            ControlReview.model_validate({'bindings': cls([Discovery.model_construct()] * 25)})
        minimal_msg = format_advisory_error(minimal_ctrl.value)
        assert minimal_msg.startswith('ValidationError: ControlReview validation failed:')
        assert '818181' not in minimal_msg and _SECRET not in minimal_msg

    # Set subclasses (where Pydantic leaves actual_length=None) also avoid metaclass __eq__/__hash__/__len__.
    class SetContract(BaseModel):
        tags: set[int] = Field(max_length=1)

    for cls in (ExplodingSet, LyingSet):
        with pytest.raises(ValidationError) as sub_set:
            SetContract.model_validate({'tags': cls({1, 2})})
        set_msg = format_advisory_error(sub_set.value)
        assert set_msg == 'ValidationError: validation failed: list too long'
        assert '818181' not in set_msg and _SECRET not in set_msg

    # loc tuple subclasses with hostile metaclasses must also be rejected via identity checks only.
    class ExplodingLoc(tuple, metaclass=ExplodingEqMeta):
        pass

    class LyingLoc(tuple, metaclass=LyingEqMeta):
        pass

    for loc_cls in (ExplodingLoc, LyingLoc):
        class SyntheticValidationError:
            title = 'Advice'

            def errors(self):
                return [{
                    'type': 'string_too_long',
                    'loc': loc_cls(('note',)),
                    'ctx': {'max_length': 320},
                    'input': 'x' * 321,
                }]

            def error_count(self):
                return 1

        loc_msg = format_advisory_validation_error(SyntheticValidationError())  # type: ignore[arg-type]
        assert loc_msg == 'ValidationError: Advice validation failed: string too long (321/320)'

    assert calls == []
