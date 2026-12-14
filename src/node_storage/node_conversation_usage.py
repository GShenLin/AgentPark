"""Cache per-trace usage from a conversation's own runtime log."""
from __future__ import annotations

import os
from functools import lru_cache

from .turn_audit_reader import hydrate_runtime_record, iter_jsonl
from .turn_model_usage import model_rounds, model_token_usage


def conversation_token_usage(directory: str) -> dict[str, dict]:
    path = os.path.join(directory, "runtime_events.jsonl")
    try:
        stat = os.stat(path)
    except FileNotFoundError:
        return {}
    return _usage_index(path, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def with_conversation_token_usage(messages: list[dict], directory: str) -> list[dict]:
    if not any(message["role"] in {"assistant", "agent"} for message in messages):
        return messages
    usage = conversation_token_usage(directory)
    missing = {**model_token_usage([]), "model_round_count": 0}
    return [
        {**message, "token_usage": usage.get(message.get("trace_id", ""), missing)}
        if message["role"] in {"assistant", "agent"} else message
        for message in messages
    ]


@lru_cache(maxsize=128)
def _usage_index(path: str, size: int, mtime_ns: int, ctime_ns: int) -> dict[str, dict]:
    by_trace: dict[str, list[dict]] = {}
    for record in iter_jsonl(path):
        event = record.get("runtime_event")
        if not isinstance(event, dict) or event.get("type") != "runtime_notice":
            continue
        if event.get("stage") not in {"provider_request_summary", "provider_request_completed"}:
            continue
        trace_id = str(record.get("trace_id") or "").strip()
        if trace_id:
            by_trace.setdefault(trace_id, []).append(hydrate_runtime_record(record, os.path.dirname(path)))
    result = {}
    for trace_id, records in by_trace.items():
        rounds = model_rounds(records)
        result[trace_id] = {**model_token_usage(rounds), "model_round_count": len(rounds)}
    return result
