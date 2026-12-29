from __future__ import annotations

import json
from typing import Any


TOOL_ERROR_LINE_WIDTH = 120
_DECLINED_STATUSES = frozenset({"declined", "rejected", "permission_denied", "policy_denied", "denied"})
_POLICY_DECLINED_STATUSES = frozenset({"permission_denied", "policy_denied"})


def _result_dict(payload: dict[str, Any]) -> dict[str, Any]:
    raw = payload.get("result")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
    return {}


def render_tool_event_lines(payload: dict[str, Any]) -> list[str]:
    event_type = str(payload.get("type") or "").strip()
    name = str(payload.get("name") or "tool").strip() or "tool"
    duration = _duration_suffix(payload.get("duration_ms"))
    nested = _result_dict(payload)

    if _is_declined(payload, nested):
        label = "[declined: policy]" if _is_policy_declined(payload, nested) else "[declined]"
        lines = [f"tool {name}: {label}{duration}"]
        reason = _decline_reason(payload, nested)
        if reason:
            lines.extend(f"  reason: {line}" for line in _error_display_lines(reason))
        return lines

    status = _tool_status(payload, event_type)
    exit_code = _exit_code(payload, nested)
    if exit_code is not None and exit_code != 0:
        header_status = status if status in {"failed", "error", "timeout"} else "failed"
        lines = [f"tool {name}: {header_status} (exit {exit_code}){duration}"]
    else:
        lines = [f"tool {name}: {status}{duration}"]

    error = str(payload.get("error") or "").strip()
    if event_type == "tool_call_end" and error:
        lines.extend(f"  error: {line}" for line in _error_display_lines(error))
    return lines


def _is_declined(payload: dict[str, Any], nested: dict[str, Any]) -> bool:
    for src in (payload, nested):
        if src.get("declined") is True:
            return True
        status = str(src.get("status") or "").strip().lower()
        if status in _DECLINED_STATUSES:
            return True
        decision = str(src.get("decision") or "").strip().lower()
        if decision in {"deny", "declined", "rejected"}:
            return True
    return False


def _is_policy_declined(payload: dict[str, Any], nested: dict[str, Any]) -> bool:
    for src in (payload, nested):
        declined_by = str(src.get("declined_by") or "").strip().lower()
        if declined_by == "policy":
            return True
        if declined_by == "user":
            return False
    for src in (payload, nested):
        status = str(src.get("status") or "").strip().lower()
        if status in _POLICY_DECLINED_STATUSES:
            return True
    return False


def _decline_reason(payload: dict[str, Any], nested: dict[str, Any]) -> str:
    for src in (payload, nested):
        for key in ("decline_reason", "reason", "error", "message"):
            text = str(src.get(key) or "").strip()
            if text:
                return text
    return ""


def _exit_code(payload: dict[str, Any], nested: dict[str, Any]) -> int | None:
    for src in (payload, nested):
        for key in ("exit_code", "returncode", "exitCode"):
            value = src.get(key)
            if isinstance(value, bool) or value is None:
                continue
            try:
                return int(value)
            except (TypeError, ValueError):
                continue
    return None


def _tool_status(payload: dict[str, Any], event_type: str) -> str:
    status = str(payload.get("status") or "").strip()
    if status:
        return status
    if event_type == "tool_call_start":
        return "running"
    return "finished"


def _duration_suffix(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        return ""
    try:
        duration_ms = max(0, int(round(float(value))))
    except (TypeError, ValueError):
        return ""
    return f" ({duration_ms} ms)"


def _error_display_lines(text: str) -> list[str]:
    wrapped: list[str] = []
    for raw_line in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw_line.rstrip()
        if not line:
            wrapped.append("")
            continue
        wrapped.extend(_wrap_line(line, TOOL_ERROR_LINE_WIDTH))
    return wrapped or [""]


def _wrap_line(line: str, width: int) -> list[str]:
    if width <= 0 or len(line) <= width:
        return [line]
    return [line[index : index + width] for index in range(0, len(line), width)]
