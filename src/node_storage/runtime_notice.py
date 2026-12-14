"""Validate runtime notices before persisting or broadcasting them."""
from typing import Any


def normalize_runtime_notice(event: dict[str, Any]) -> dict[str, Any]:
    message = str(event.get("message") or "").strip()
    if not message:
        raise ValueError("runtime_notice requires message")
    normalized = {"type": "runtime_notice", "message": message,
                  "source": str(event.get("source") or "runtime").strip() or "runtime"}
    for key in ("stage", "name", "call_id", "provider"):
        value = str(event.get(key) or "").strip()
        if value:
            normalized[key] = value
    if "retry" in event:
        normalized["retry"] = _normalize_retry(event["retry"])
    return normalized


def _normalize_retry(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("runtime_notice.retry must be an object")
    error = value.get("error")
    if not isinstance(error, str) or not error.strip():
        raise ValueError("runtime_notice.retry requires a display error")
    for key in ("attempt", "retry_at_ms"):
        if type(value.get(key)) is not int or value[key] < 1:
            raise ValueError(f"runtime_notice.retry.{key} must be a positive integer")
    if value.get("reason") == "model_unavailable":
        if "max_retries" not in value or value["max_retries"] is not None:
            raise ValueError("model_unavailable requires an explicit null max_retries")
        return {"reason": "model_unavailable", "error": error.strip(), "attempt": value["attempt"],
                "max_retries": None, "retry_at_ms": value["retry_at_ms"]}
    if type(value.get("max_retries")) is not int or value["max_retries"] < 1:
        raise ValueError("runtime_notice.retry.max_retries must be a positive integer")
    if value["attempt"] > value["max_retries"]:
        raise ValueError("runtime_notice.retry.attempt exceeds max_retries")
    return {"error": error.strip(), "attempt": value["attempt"],
            "max_retries": value["max_retries"], "retry_at_ms": value["retry_at_ms"]}
