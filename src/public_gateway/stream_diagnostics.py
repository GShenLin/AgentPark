from __future__ import annotations

import re
from typing import Any


_ERROR_EVENTS = {"error", "response.failed", "response.error", "response.incomplete"}
_IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}")
_PARAMETER = re.compile(r"[a-zA-Z_][a-zA-Z0-9_.\[\]-]{0,95}")
_RESPONSE_ID = re.compile(r"(?:resp|msg)_[a-zA-Z0-9_-]{1,96}")
_REQUEST_ID = re.compile(r"(?:req|request)_[a-zA-Z0-9_-]{1,96}")


def stream_response_id(payload: dict[str, Any]) -> str | None:
    response = _object(payload.get("response"))
    return _field(response.get("id"), _RESPONSE_ID) or _field(payload.get("response_id"), _RESPONSE_ID)


def describe_stream_error(
    frame: bytes, payload: dict[str, Any], response_id: str | None,
) -> dict[str, str | int] | None:
    event = payload.get("type")
    if not isinstance(event, str) or event not in _ERROR_EVENTS:
        event = next(
            (line[6:].strip().decode("ascii", errors="replace")
             for line in frame.splitlines() if line.startswith(b"event:")),
            "",
        )
    response = _object(payload.get("response"))
    error = _object(payload.get("error")) or _object(response.get("error"))
    incomplete = _object(response.get("incomplete_details")) or _object(payload.get("incomplete_details"))
    if event not in _ERROR_EVENTS and not (payload.get("error") or response.get("error")):
        return None

    # Persist only structured diagnostic identifiers. Provider messages can
    # quote prompts, tool output, credentials, URLs or raw request values.
    diagnostics: dict[str, str | int] = {"eventType": event if event in _ERROR_EVENTS else "error"}
    for name, value in (
        ("code", _field(error.get("code"), _IDENTIFIER) or _field(payload.get("code"), _IDENTIFIER)),
        ("errorType", _field(error.get("type"), _IDENTIFIER)),
        ("parameter", _field(error.get("param"), _PARAMETER) or _field(payload.get("param"), _PARAMETER)),
        ("incompleteReason", _field(incomplete.get("reason"), _IDENTIFIER)),
        ("responseId", response_id),
        ("upstreamRequestId", _field(error.get("request_id"), _REQUEST_ID) or _field(payload.get("request_id"), _REQUEST_ID)),
    ):
        if value:
            diagnostics[name] = value
    sequence_number = payload.get("sequence_number")
    if type(sequence_number) is int and 0 <= sequence_number <= 1_000_000_000:
        diagnostics["sequenceNumber"] = sequence_number
    status = error.get("status")
    if type(status) is int and 400 <= status <= 599:
        diagnostics["upstreamStatus"] = status
    return diagnostics


def _object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _field(value: object, pattern: re.Pattern[str]) -> str | None:
    if isinstance(value, str) and pattern.fullmatch(value):
        if not value.lower().startswith(("sk-", "apg_", "bearer-", "eyj")):
            return value
    return None
