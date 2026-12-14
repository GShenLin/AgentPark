"""Shared model-round projection and reported token totals for audit and chat."""
from __future__ import annotations

from typing import Any

from .turn_audit_time import normalize_audit_timestamp


def model_rounds(records: list[dict[str, Any]], provider_id: str = "") -> list[dict[str, Any]]:
    rounds: dict[int, dict[str, Any]] = {}
    for record in records:
        event = record.get("runtime_event")
        if not isinstance(event, dict) or event.get("type") != "runtime_notice":
            continue
        stage = str(event.get("stage") or "")
        if stage not in {"provider_request_summary", "provider_request_completed"}:
            continue
        payload = (
            record.get("provider_request_summary")
            if stage == "provider_request_summary"
            else record.get("provider_request_completion")
        )
        if not isinstance(payload, dict):
            payload = _notice_payload(event)
        request_index = _int_or_none(payload.get("request_index"))
        if request_index is None:
            continue
        item = rounds.setdefault(
            request_index,
            {
                "request_index": request_index,
                "started_at": "",
                "completed_at": "",
                "provider": str(event.get("provider") or provider_id),
                "request": None,
                "response": None,
            },
        )
        if stage == "provider_request_summary":
            item["started_at"] = normalize_audit_timestamp(str(record.get("ts") or ""))
            item["request"] = payload
        else:
            item["completed_at"] = normalize_audit_timestamp(str(record.get("ts") or ""))
            item["response"] = payload
    return [rounds[key] for key in sorted(rounds)]


def model_token_usage(model_rounds: list[dict[str, Any]]) -> dict[str, dict[str, int | None]]:
    totals = dict.fromkeys(("input_tokens", "output_tokens"), 0)
    reported_rounds = dict.fromkeys(totals, 0)
    for item in model_rounds:
        response = item["response"]
        usage = response.get("usage") if response is not None else None
        if not isinstance(usage, dict):
            continue
        for key in totals:
            value = usage.get(key)
            if type(value) is int and value >= 0:
                totals[key] += value
                reported_rounds[key] += 1
    return {
        key: {"total": total if reported_rounds[key] else None, "reported_rounds": reported_rounds[key]}
        for key, total in totals.items()
    }


def _notice_payload(event: dict[str, Any]) -> dict[str, Any]:
    import json

    value = event.get("message_artifact", event.get("message"))
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return {}
    try:
        payload = json.loads(value)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _int_or_none(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
