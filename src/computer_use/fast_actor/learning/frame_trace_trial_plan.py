"""Plan-field normalization for opt-in frame-trace latest_trial snapshots."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

MAX_PLAN_ITEMS = 8
# Diagnostic sentinel for an explicitly provided but non-integer/negative beats value.
# Never represents a source value, real beat count, or execution; canonical readers reject < 1.
INVALID_BEATS_CODE = -1
# Diagnostic marker indicating guard_controls records only the canonical primary control because
# raw guard_controls was explicitly non-empty with zero usable keys; not declared plan or presses.
GUARD_CONTROLS_SOURCE_CONTROL_ONLY = 'control_only'


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def _is_exact_nonempty_str(value: Any) -> bool:
    return type(value) is str and len(value) > 0


_NATIVE_NONEMPTY_CONTAINERS = (str, list, tuple, set, frozenset, dict)


def snapshot_guard_controls(value: Any, *, limit: int = MAX_PLAN_ITEMS) -> list[str] | None:
    """Copy deduplicated non-empty control names up to limit, preserving sequence order."""
    if not isinstance(value, (list, tuple, set, frozenset)):
        return None
    raw = (
        sorted(item for item in list(value) if _is_nonempty_str(item))
        if isinstance(value, (set, frozenset))
        else list(value)
    )
    seen: set[str] = set()
    unique: list[str] = []
    for item in raw:
        if _is_nonempty_str(item) and item not in seen:
            seen.add(item)
            unique.append(item)
            if len(unique) == limit:
                break
    return unique or None


def is_nonempty_raw_controls(value: Any) -> bool:
    """Check non-emptiness for exact native collections and JSON scalars without subclass callbacks."""
    raw_type = type(value)
    if raw_type is bool:
        return value
    if raw_type is int or raw_type is float:
        return value != 0
    if any(raw_type is native for native in _NATIVE_NONEMPTY_CONTAINERS):
        return len(value) > 0
    return False


def snapshot_beats(latest: Mapping[str, Any]) -> tuple[bool, int | None]:
    """Normalize optional beats while distinguishing absent, None, valid non-negative int, and invalid."""
    if 'beats' not in latest:
        return False, None
    raw = latest['beats']
    if raw is None:
        return True, None
    return (True, raw) if (_is_strict_int(raw) and raw >= 0) else (True, INVALID_BEATS_CODE)


def _has_later_beat(primary_yielded: list[dict[str, Any]] | None) -> bool:
    return isinstance(primary_yielded, list) and any(entry['beat'] > 0 for entry in primary_yielded)


def apply_trial_plan_fields(
    summary: dict[str, Any],
    latest: Mapping[str, Any],
    primary_yielded: list[dict[str, Any]] | None,
) -> None:
    """Attach bounded plan/fallback diagnostics aligned with canonical trial readback semantics."""
    has_beats, beats_val = snapshot_beats(latest)
    has_raw_controls = 'guard_controls' in latest
    controls = snapshot_guard_controls(latest['guard_controls']) if has_raw_controls else None
    truthy_invalid = False
    if 'used_fallback' in latest:
        raw_fallback = latest['used_fallback']
        if isinstance(raw_fallback, bool):
            summary['used_fallback'] = raw_fallback
            if raw_fallback:
                return
        else:
            truthy_invalid = bool(raw_fallback)
            summary['used_fallback_invalid'] = 'truthy' if truthy_invalid else 'falsy'

    has_later = _has_later_beat(primary_yielded)
    if not truthy_invalid:
        if has_beats:
            summary['beats'] = beats_val
        if controls is not None:
            summary['guard_controls'] = controls
        elif (
            has_raw_controls
            and beats_val is None
            and has_later
            and _is_exact_nonempty_str(summary.get('control'))
            and is_nonempty_raw_controls(latest['guard_controls'])
        ):
            summary['guard_controls'] = [summary['control']]
            summary['guard_controls_source'] = GUARD_CONTROLS_SOURCE_CONTROL_ONLY
        return

    declared_plan: dict[str, Any] = {}
    if has_beats:
        declared_plan['beats'] = beats_val
    if controls is not None:
        first_control = summary.get('control')
        has_extra = any(ctrl != first_control for ctrl in controls)
        if has_extra or has_later:
            declared_plan['guard_controls'] = controls
        else:
            summary['guard_controls'] = controls
    if declared_plan:
        summary['declared_plan'] = declared_plan
