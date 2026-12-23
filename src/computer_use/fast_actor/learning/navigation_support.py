"""Immutable planning snapshot contracts, schema constraints, and safe client cleanup."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import inspect
from types import MappingProxyType
from typing import Any

from ..structured_review_trace import safe_exception_name
from .route_probes import ProbeEvidence, constrain_assessment_schema

_MISSING = object()


class InvalidResearchQuestion(ValueError):
    """The planner selected an unknown public research index. Never start research or retire the probe."""


class InvalidQuestionCatalog(ValueError):
    """The supplied public_questions mapping violates the non-negative int -> non-blank str contract."""


@dataclass(frozen=True)
class PlanSnapshot:
    """Immutable per-request payload and citable-ID bindings captured on the consult thread."""
    prompt_text: str
    images: tuple[tuple[str, str, str], ...]
    probe_evidence: ProbeEvidence | None
    public_questions: Mapping[int, str] | None


def freeze_public_questions(raw: Any) -> Mapping[int, str]:
    """Validate and freeze a public_questions mapping without coercing or silently dropping entries."""
    if not isinstance(raw, Mapping):
        raise InvalidQuestionCatalog('Public question catalog must be a mapping.')
    frozen: dict[int, str] = {}
    for key, value in raw.items():
        if type(key) is not int or key < 0:
            raise InvalidQuestionCatalog('Public question catalog keys must be non-negative integers.')
        if not isinstance(value, str) or not value.strip():
            raise InvalidQuestionCatalog('Public question catalog values must be non-blank strings.')
        frozen[key] = value
    return MappingProxyType(frozen)


def constrain_public_question_schema(schema: dict[str, Any], public_questions: Mapping[int, str]) -> None:
    """Constrain public_question to the exact question indices supplied in this request or null."""
    props = schema.get('properties')
    if not isinstance(props, dict) or not isinstance(props.get('public_question'), dict):
        raise ValueError('Research course schema is missing public_question property.')
    question_ids = sorted({idx for idx in public_questions if type(idx) is int and idx >= 0})
    desc = str(props['public_question'].get('description') or '').strip()
    if question_ids:
        note = f'Allowed public_question index: {question_ids}, or null.'
        constrained: dict[str, Any] = {
            'anyOf': [
                {'type': 'integer', 'enum': question_ids},
                {'type': 'null'},
            ],
            'description': f'{desc} {note}' if desc else note,
        }
    else:
        note = 'No public_questions are available; must be null.'
        constrained = {
            'type': 'null',
            'description': f'{desc} {note}' if desc else note,
        }
    props['public_question'] = constrained


def plan_schema_constraints(
    probe_evidence: ProbeEvidence | None,
    public_questions: Mapping[int, str] | None,
) -> Callable[[dict[str, Any]], None] | None:
    """Build a per-request schema constrain callback bound to immutable evidence and question IDs."""
    if probe_evidence is None and public_questions is None:
        return None

    def constrain(schema: dict[str, Any]) -> None:
        if probe_evidence is not None:
            constrain_assessment_schema(schema, probe_evidence)
        if public_questions is not None:
            constrain_public_question_schema(schema, public_questions)

    return constrain


def _read_pending_close_error(client: Any) -> tuple[Exception | None, Exception | None]:
    """Dynamically fetch and invoke optional client.consume_close_error at most once."""
    try:
        declared = inspect.getattr_static(client, 'consume_close_error', _MISSING) is not _MISSING
    except Exception:
        declared = False
    try:
        consume = getattr(client, 'consume_close_error')
    except AttributeError as read_exc:
        return (None, read_exc) if declared else (None, None)
    except Exception as read_exc:
        return None, read_exc
    if not callable(consume):
        return None, TypeError('consume_close_error is not callable')
    try:
        pending = consume()
    except Exception as read_exc:
        return None, read_exc
    if pending is None:
        return None, None
    if isinstance(pending, Exception):
        return pending, None
    return None, TypeError('consume_close_error returned an invalid value')


def close_plan_client(client: Any) -> tuple[Exception | None, str | None]:
    """Close client at most once and consume any deferred close error at most once."""
    close_exc: Exception | None = None
    try:
        client.close()
    except Exception as exc:
        close_exc = exc
    if close_exc is not None:
        return close_exc, 'client_close_failed'
    pending_close, read_exc = _read_pending_close_error(client)
    if pending_close is not None:
        return pending_close, 'client_close_failed'
    if read_exc is not None:
        return read_exc, 'close_error_read_failed'
    return None, None


def sanitize_cleanup_error(exc: Exception, *, reason: str) -> dict[str, str]:
    """Return bounded, sanitized cleanup metadata using closed-set exception names only."""
    try:
        error_type = safe_exception_name(exc)
    except Exception:
        error_type = 'UnknownError'
    return {
        'stage': 'client_close',
        'reason': reason,
        'error_type': error_type,
    }
