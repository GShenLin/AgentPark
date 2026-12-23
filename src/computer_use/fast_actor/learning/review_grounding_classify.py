"""Proven grounding/admission rejection classification and bounded safe error summaries."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import re
from typing import Any

from ..structured_review_trace import safe_exception_name
from .review_error_classify import MAX_DIAGNOSTIC_ISSUES, bound_issue_dicts, match_validator_message

MAX_ERROR_SUMMARY_CHARS = 220


@dataclass(frozen=True)
class ExtractedGroundingIssues:
    """Verified, deduplicated grounding issues preserving true total count alongside the bounded slice."""

    issues: tuple[dict[str, str], ...]
    total_count: int
    truncated: bool


EMPTY_GROUNDING_ISSUES = ExtractedGroundingIssues(
    issues=({'path': '<review>', 'type': 'grounding_rejected'},),
    total_count=1,
    truncated=False,
)

_SAFE_PROVEN_PATH_RE = re.compile(
    r'^(?:<review>|evidence_frame|terminal_evidence(?:\.frame)?|public_question|change|'
    r'designs(?:\[\d{1,4}\]\.(?:example|contact))?|encounters\[\d{1,4}\]\.(?:first|last)|'
    r'strikes\[\d{1,4}\](?:\.(?:windup|contact))?|false_alarms\[\d{1,4}\])$'
)
_TRUSTED_GROUNDING_TYPES: dict[str, str] = {
    k: k for k in (
        'undisplayed_frame',
        'non_ordered_strike',
        'non_candidate_false_alarm',
        'no_displayed_loss_frame',
        'non_loss_design_contact',
        'strike_false_alarm_conflict',
        'missing_terminal_evidence',
        'unknown_public_question',
        'empty_experiment_change',
        'ungrounded_defeat_outcome',
        'mismatched_visible_defeat_outcome',
        'actor_claim_cannot_certify_outcome',
        'mismatched_ambiguous_outcome',
        'ungrounded_progress_outcome',
        'inconsistent_terminal_outcome',
        'grounding_rejected',
    )
}

_KNOWN_VALUE_ERROR_RULES: tuple[tuple[str, str, str], ...] = (
    ('Memory admission requires structured terminal_evidence', 'terminal_evidence', 'missing_terminal_evidence'),
    ('Memory admission rejected: evidence_frame=', 'evidence_frame', 'unrecorded_frame'),
    ('Memory admission rejected: terminal_evidence.frame=', 'terminal_evidence.frame', 'unrecorded_frame'),
    ('Review requires structured terminal_evidence.', 'terminal_evidence', 'missing_terminal_evidence'),
    ('Review cites frames not supplied to the reviewer.', '<review>', 'undisplayed_frame'),
    ('Review cites undisplayed frames.', '<review>', 'undisplayed_frame'),
    ('Review selected an unknown or already researched question.', 'public_question', 'unknown_public_question'),
    ('A new attempt requires a concrete experiment.', 'change', 'empty_experiment_change'),
    ('Review has non-ordered strike frames:', 'strikes', 'non_ordered_strike'),
    ('Review cited non-candidate false_alarms=', 'false_alarms', 'non_candidate_false_alarm'),
    ('Review proposed designs when no discrete loss frame is displayed', 'designs', 'no_displayed_loss_frame'),
    ('Review design contact must be a displayed loss frame', 'designs', 'non_loss_design_contact'),
    ('Contradictory strike and false_alarms labels:', 'strikes', 'strike_false_alarm_conflict'),
    ('UI binding cited an unseen frame.', 'labels', 'undisplayed_frame'),
    ('A non-gameplay label cannot set locomotion.', 'labels', 'non_gameplay_locomotion'),
    ('Multiple observations required for meter identification.', '<meter>', 'insufficient_frames'),
    ('Unknown meter observation.', 'player_bar', 'undisplayed_frame'),
    ('No recorded frames to review.', '<review>', 'no_recorded_frames'),
    ('At least one displayed frame is required.', '<review>', 'no_displayed_frames'),
)


def _grounding_result(
    raw_issues: Sequence[dict[str, Any]],
    *,
    total_count: int | None = None,
    scan_truncated: bool = False,
    stage: str = 'grounding_validation',
    kind: str = 'grounding_rejected',
) -> dict[str, Any]:
    issues, count, truncated = bound_issue_dicts(
        raw_issues, total_count=total_count, scan_truncated=scan_truncated,
    )
    primary_reason = issues[0]['type'] if issues else kind
    out: dict[str, Any] = {
        'stage': stage,
        'kind': kind,
        'error_type': 'ValueError',
        'reason': primary_reason,
        'error_count': count,
        'issues': issues,
    }
    if truncated:
        out['truncated'] = True
    return out


def build_grounding_failure(
    extracted: ExtractedGroundingIssues,
    *,
    diag_entry: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Construct a bounded grounding failure directly from verified ExtractedGroundingIssues."""
    issues = [dict(item) for item in extracted.issues] or [{'path': '<review>', 'type': 'grounding_rejected'}]
    out: dict[str, Any] = {
        'stage': 'grounding_validation',
        'kind': 'grounding_rejected',
        'error_type': 'ValueError',
        'reason': issues[0]['type'],
        'error_count': extracted.total_count,
        'issues': issues,
    }
    if extracted.truncated:
        out['truncated'] = True
    if diag_entry is not None:
        out['diagnostic_errors'] = [dict(diag_entry)]
    return out


def _dedupe_grounding_items(
    raw_items: Sequence[dict[str, str]],
    *,
    limit: int = MAX_DIAGNOSTIC_ISSUES,
) -> ExtractedGroundingIssues:
    """Deduplicate sanitized grounding items while preserving true unique count and truncation."""
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    truncated = False
    for item in raw_items:
        key = (item['path'], item['type'])
        if key in seen:
            continue
        seen.add(key)
        if len(out) >= limit:
            truncated = True
            continue
        out.append({'path': item['path'], 'type': item['type']})
    if not out:
        return EMPTY_GROUNDING_ISSUES
    return ExtractedGroundingIssues(issues=tuple(out), total_count=len(seen), truncated=truncated)


def extract_safe_proven_items(raw_items: Sequence[tuple[str, str]]) -> ExtractedGroundingIssues:
    """Validate proven `(path, type)` pairs against strict allowlists without calling bound_issue_dicts."""
    sanitized: list[dict[str, str]] = []
    for raw_path, raw_type in raw_items:
        path = raw_path if (type(raw_path) is str and _SAFE_PROVEN_PATH_RE.match(raw_path)) else '<review>'
        issue_type = (
            _TRUSTED_GROUNDING_TYPES.get(raw_type, 'grounding_rejected')
            if type(raw_type) is str else 'grounding_rejected'
        )
        sanitized.append({'path': path, 'type': issue_type})
    return _dedupe_grounding_items(sanitized)


def classify_proven_grounding_issues(
    raw_items: ExtractedGroundingIssues | Sequence[tuple[str, str]],
) -> dict[str, Any]:
    """Validate and bound proven `(path, type)` pairs emitted directly by check_review_evidence."""
    extracted = raw_items if isinstance(raw_items, ExtractedGroundingIssues) else extract_safe_proven_items(raw_items)
    return _grounding_result(
        extracted.issues, total_count=extracted.total_count, scan_truncated=extracted.truncated,
    )


def extract_debrief_check_items(
    reviewed: Any,
    frames: set[int],
    questions: set[int],
) -> ExtractedGroundingIssues:
    """Extract ordered failing `(path, type)` items for Debrief.check() without calling bound_issue_dicts."""
    from .contracts import validate_terminal_outcome

    terminal = getattr(reviewed, 'terminal_evidence', None)
    if terminal is None:
        return _dedupe_grounding_items([{'path': 'terminal_evidence', 'type': 'missing_terminal_evidence'}])
    try:
        validate_terminal_outcome(getattr(reviewed, 'outcome', ''), terminal)
    except ValueError as exc:
        try:
            reason = match_validator_message(str(exc)) or 'inconsistent_terminal_outcome'
        except Exception:
            reason = 'inconsistent_terminal_outcome'
        return _dedupe_grounding_items([{'path': 'terminal_evidence', 'type': reason}])

    undisplayed: list[dict[str, str]] = []
    if getattr(reviewed, 'evidence_frame', None) not in frames:
        undisplayed.append({'path': 'evidence_frame', 'type': 'undisplayed_frame'})
    if terminal.frame is not None and terminal.frame not in frames:
        undisplayed.append({'path': 'terminal_evidence.frame', 'type': 'undisplayed_frame'})
    for i, item in enumerate(getattr(reviewed, 'encounters', ()) or ()):
        if item.first not in frames:
            undisplayed.append({'path': f'encounters[{i}].first', 'type': 'undisplayed_frame'})
        if item.last not in frames:
            undisplayed.append({'path': f'encounters[{i}].last', 'type': 'undisplayed_frame'})
    for i, item in enumerate(getattr(reviewed, 'designs', ()) or ()):
        if item.example not in frames:
            undisplayed.append({'path': f'designs[{i}].example', 'type': 'undisplayed_frame'})
        if item.contact not in frames:
            undisplayed.append({'path': f'designs[{i}].contact', 'type': 'undisplayed_frame'})
    if undisplayed:
        return _dedupe_grounding_items(undisplayed)

    public_question = getattr(reviewed, 'public_question', None)
    if public_question is not None and public_question not in questions:
        return _dedupe_grounding_items([{'path': 'public_question', 'type': 'unknown_public_question'}])
    if getattr(reviewed, 'resume', False) and not str(getattr(reviewed, 'change', '')).strip():
        return _dedupe_grounding_items([{'path': 'change', 'type': 'empty_experiment_change'}])
    return EMPTY_GROUNDING_ISSUES


def classify_debrief_check_rejection(
    reviewed: Any,
    frames: set[int] | None = None,
    questions: set[int] | None = None,
) -> dict[str, Any]:
    """Classify rejections raised by Debrief.check() (before check_review_evidence executes)."""
    extracted = (
        reviewed if isinstance(reviewed, ExtractedGroundingIssues)
        else extract_debrief_check_items(reviewed, frames or set(), questions or set())
    )
    return _grounding_result(
        extracted.issues, total_count=extracted.total_count, scan_truncated=extracted.truncated,
    )


def classify_value_error(exc: ValueError, *, stage: str = 'grounding_validation') -> dict[str, Any]:
    """Classify known static ValueError messages without ever echoing raw exception text."""
    kind = 'admission_rejected' if stage in ('memory_admission', 'publish_admission') else 'grounding_rejected'
    try:
        msg = str(exc)
    except Exception as diag_exc:
        out = _grounding_result([{'path': '<review>', 'type': kind}], stage=stage, kind=kind)
        out['diagnostic_errors'] = [{'stage': 'value_format', 'error_type': safe_exception_name(diag_exc)}]
        return out
    for prefix, path, reason in _KNOWN_VALUE_ERROR_RULES:
        if msg.startswith(prefix):
            return _grounding_result([{'path': path, 'type': reason}], stage=stage, kind=kind)
    matched = match_validator_message(msg)
    if matched is not None:
        return _grounding_result([{'path': 'terminal_evidence', 'type': matched}], stage=stage, kind=kind)
    return _grounding_result([{'path': '<review>', 'type': kind}], stage=stage, kind=kind)


def _format_issue_detail(failure: dict[str, Any]) -> str:
    issues = failure.get('issues')
    if isinstance(issues, list) and issues and isinstance(issues[0], dict):
        first = issues[0]
        path = str(first.get('path') or '<root>')
        issue_type = str(first.get('type') or 'validation_error')
        actual, max_len, min_len = first.get('actual_length'), first.get('max_length'), first.get('min_length')
        reason = first.get('reason')
        if type(actual) is int and type(max_len) is int:
            qualifier = f'{issue_type} {actual}/{max_len}'
        elif type(actual) is int and type(min_len) is int:
            qualifier = f'{issue_type} {actual}/{min_len}'
        elif isinstance(reason, str) and reason:
            qualifier = f'{issue_type}:{reason}'
        else:
            qualifier = issue_type
        total = failure.get('error_count')
        more = f' (+{total - 1} more)' if type(total) is int and total > 1 else ''
        return f"{failure['stage']} on {path} ({qualifier}){more}"
    kind, reason = failure.get('kind'), str(failure.get('reason') or 'error')
    err_type = str(failure.get('error_type') or 'Exception')
    if kind == 'response_error':
        if err_type == 'JSONDecodeError':
            return f"{failure['stage']} ({err_type}: {reason})"
        return f'tool_response ({reason})'
    if kind == 'request_error' and type(failure.get('http_status')) is int:
        return f"request ({reason} HTTP {failure['http_status']})"
    if kind == 'transport_error':
        parts = [reason]
        if isinstance(failure.get('timeout_phase'), str):
            parts.append(f"phase={failure['timeout_phase']}")
        if type(failure.get('curl_exit_code')) is int and 0 <= failure['curl_exit_code'] <= 999:
            parts.append(f"curl={failure['curl_exit_code']}")
        if len(parts) > 1:
            return f"request ({' '.join(parts)})"
        return f"request ({err_type}: {reason})"
    substage = failure.get('substage')
    if isinstance(substage, str) and substage:
        return f"{failure['stage']}.{substage} ({err_type}: {reason})"
    return f"{failure['stage']} ({err_type}: {reason})"


def _attempt_signature(entry: dict[str, Any]) -> tuple[str, str, str]:
    stage = str(entry.get('stage') or '')
    issues = entry.get('issues')
    if isinstance(issues, list) and issues and isinstance(issues[0], dict):
        return stage, str(issues[0].get('path') or ''), str(issues[0].get('type') or '')
    return stage, '', str(entry.get('reason') or '')


def format_safe_error_summary(
    *,
    stage: str,
    final_failure: dict[str, Any],
    active_call: dict[str, Any] | None = None,
    committed: bool = False,
) -> str:
    """Synthesize a bounded, readable, non-leaking error summary strictly from sanitized diagnostics."""
    detail = _format_issue_detail(final_failure)
    if stage == 'client_close' and committed:
        text = f"client_close failed after commit ({final_failure['error_type']}: {final_failure['reason']})"
    elif active_call is not None and active_call.get('outcome') == 'failed':
        call_name = str(active_call.get('call') or stage)
        pass_index = active_call.get('pass_index')
        label = f'{call_name} pass {pass_index}' if (call_name == 'debrief_episode' and type(pass_index) is int and pass_index > 1) else call_name
        if active_call.get('transport_retry'):
            label = f'{label} [10f retry]'
        attempts = active_call.get('attempts')
        attempt_errors = active_call.get('attempt_errors') if isinstance(active_call.get('attempt_errors'), list) else []
        stages = [str(e.get('stage')) for e in attempt_errors if isinstance(e, dict) and isinstance(e.get('stage'), str)]
        signatures = {_attempt_signature(e) for e in attempt_errors if isinstance(e, dict)}
        if type(attempts) is int and attempts > 1 and len(set(stages)) > 1:
            text = f"{label} failed ({attempts} attempts; {' -> '.join(stages[:6])}): final {detail}"
        elif type(attempts) is int and attempts > 1 and len(signatures) > 1:
            text = f"{label} failed ({attempts} attempts; mixed {stages[0] if stages else 'retry'}): final {detail}"
        elif type(attempts) is int and attempts > 1:
            text = f'{label} failed ({attempts} attempts; repeated): {detail}'
        elif type(attempts) is int and attempts == 1:
            text = f'{label} failed (1 attempt): {detail}'
        else:
            text = f'{label} failed: {detail}'
    else:
        text = detail if detail.startswith(stage) else f'{stage} failed: {detail}'

    if len(text) > MAX_ERROR_SUMMARY_CHARS:
        return text[:MAX_ERROR_SUMMARY_CHARS - 3].rstrip() + '...'
    return text
