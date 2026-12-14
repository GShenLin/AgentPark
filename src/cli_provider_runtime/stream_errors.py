"""Translate provider stream failures without exposing arbitrary response fields."""
from __future__ import annotations

from typing import Any

from src.providers.model_recovery import explicit_model_status

from .contracts import CodexProtocolError


_ERROR_TYPES = ("response.failed", "response.error", "error")
_RETRY_HEADERS = {"retry-after", "retry-after-ms", "x-should-retry"}


def safe_retry_headers(headers: dict[str, Any]) -> dict[str, str]:
    return {
        key.lower(): value for key, value in headers.items()
        if key.lower() in _RETRY_HEADERS and isinstance(value, str) and "\n" not in value and "\r" not in value
    }


def stream_error_payload(event: dict[str, Any]) -> dict[str, Any] | None:
    """Project a Responses or Chat error onto the error envelope common to both."""
    response = event.get("response") if isinstance(event.get("response"), dict) else {}
    error = response.get("error")
    if error is None:
        error = event.get("error")
    if error is None and event.get("type") not in _ERROR_TYPES and response.get("status") != "failed":
        return None
    if isinstance(error, str):
        error = {"message": error}
    elif error is None:
        error = {}
    elif not isinstance(error, dict):
        raise CodexProtocolError("Provider stream error must be an object or a message.")

    # Event names (e.g. response.failed) are distinct from the provider's error type.
    result: dict[str, Any] = {}
    for key in ("type", "code", "message", "param", "request_id"):
        value = error.get(key)
        if key != "type" and value is None:
            value = event.get(key)
        if isinstance(value, str) and value.strip():
            result[key] = value
    result.setdefault("type", "agentpark_gateway_error")
    if "message" not in result:
        result["message"] = result.get("code") or "Provider stream failed without a message."
    status = explicit_model_status(error, event, response)
    if status is not None:
        result["status"] = status

    # Some providers put retry advice on the event, others on the nested error.
    headers = {}
    for obj in (event, response, error):
        if isinstance(obj.get("headers"), dict):
            headers.update({k.lower(): v for k, v in obj["headers"].items() if isinstance(v, str)})
    if safe := safe_retry_headers(headers):
        result["headers"] = safe
    request_id = response.get("request_id") or headers.get("x-request-id")
    if isinstance(request_id, str) and request_id.strip():
        result.setdefault("request_id", request_id)
    return result
