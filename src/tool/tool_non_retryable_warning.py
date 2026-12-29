"""Trusted non-retryable tool warning formatter without raw payload text leakage."""
from __future__ import annotations

import json
import re

from .tool_execution_result import TERMINAL_ERROR_STATUSES


_SAFE_TOOL_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
_NON_RETRYABLE_BLOCKED_STATUSES = frozenset({
    "blocked",
    "locked",
    "locked_or_readonly",
    "permission_denied",
    "declined",
    "policy_denied",
})
_CONTROLLED_WARNING_STATUSES = frozenset(TERMINAL_ERROR_STATUSES)


def _trusted_tool_identifier(tool_name: object) -> str:
    if isinstance(tool_name, str):
        candidate = tool_name.strip()
        if candidate and _SAFE_TOOL_NAME_RE.fullmatch(candidate):
            return candidate
    return "tool"


def build_non_retryable_tool_warning(tool_name: object, cleaned_result: object) -> str | None:
    if not isinstance(cleaned_result, str):
        return None
    try:
        payload = json.loads(cleaned_result)
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None

    raw_status = str(payload.get("status") or "").strip().lower()
    retryable = payload.get("retryable")
    if retryable is not False and raw_status not in _NON_RETRYABLE_BLOCKED_STATUSES:
        return None

    controlled_status = raw_status if raw_status in _CONTROLLED_WARNING_STATUSES else "error"
    safe_tool_name = _trusted_tool_identifier(tool_name)
    return (
        f"Tool {safe_tool_name} returned a non-retryable result ({controlled_status}). "
        "See the tool output for details. Do not retry this call until external conditions change."
    )


__all__ = ["build_non_retryable_tool_warning"]
