"""Cache per-trace usage from a conversation's own runtime log."""
from __future__ import annotations

import os
from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock

from src.native import jsonl as _native_jsonl

from .turn_audit_reader import hydrate_runtime_record, iter_jsonl
from .turn_model_usage import model_rounds, model_token_usage

_USAGE_STAGES = {"provider_request_summary", "provider_request_completed"}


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


@dataclass(frozen=True)
class _CachedUsage:
    size: int
    mtime_ns: int
    ctime_ns: int
    head: bytes
    tail: bytes
    rounds_by_trace: dict[str, dict[int, tuple[int | None, int | None]]]
    result: dict[str, dict]


class _IncrementalUsageIndex:
    def __init__(self, maxsize: int = 128) -> None:
        self._maxsize = maxsize
        self._entries: OrderedDict[str, _CachedUsage] = OrderedDict()
        self._lock = Lock()

    def cache_clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __call__(self, path: str, size: int, mtime_ns: int, ctime_ns: int) -> dict[str, dict]:
        key = os.path.normcase(os.path.abspath(path))
        with self._lock:
            prev = self._entries.get(key)
            if prev is not None and prev.size == size and prev.mtime_ns == mtime_ns and prev.ctime_ns == ctime_ns:
                self._entries.move_to_end(key)
                return prev.result

        if _native_jsonl.is_available():
            entry = self._scan_native(path, size, mtime_ns, ctime_ns, prev)
        else:
            entry = self._scan_python(path, size, mtime_ns, ctime_ns)

        with self._lock:
            self._entries[key] = entry
            self._entries.move_to_end(key)
            if len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)
        return entry.result

    def _scan_native(
        self, path: str, size: int, mtime_ns: int, ctime_ns: int, prev: _CachedUsage | None,
    ) -> _CachedUsage:
        can_append = prev is not None and prev.ctime_ns == ctime_ns and size > prev.size
        incremental, _, head, tail, delta_entries = _native_jsonl.extract_runtime_usage_incremental(
            path,
            size,
            prev.size if can_append else 0,
            prev.head if can_append else None,
            prev.tail if can_append else None,
        )
        if incremental and prev is not None:
            if not delta_entries:
                return _CachedUsage(size, mtime_ns, ctime_ns, bytes(head), bytes(tail), prev.rounds_by_trace, prev.result)
            rounds_by_trace = {tid: dict(rounds) for tid, rounds in prev.rounds_by_trace.items()}
            result = dict(prev.result)
        else:
            rounds_by_trace = {}
            result = {}

        dirty_traces: set[str] = set()
        for trace_id, request_index, is_completed, input_tokens, output_tokens in delta_entries:
            rounds = rounds_by_trace.setdefault(trace_id, {})
            if is_completed:
                rounds[request_index] = (input_tokens, output_tokens)
            else:
                rounds.setdefault(request_index, (None, None))
            dirty_traces.add(trace_id)

        for trace_id in dirty_traces:
            result[trace_id] = _aggregate_trace_rounds(rounds_by_trace[trace_id])
        return _CachedUsage(size, mtime_ns, ctime_ns, bytes(head), bytes(tail), rounds_by_trace, result)

    def _scan_python(self, path: str, size: int, mtime_ns: int, ctime_ns: int) -> _CachedUsage:
        by_trace: dict[str, list[dict]] = {}
        directory = os.path.dirname(path)
        for record in iter_jsonl(path):
            _append_usage_record(record, directory, by_trace)
        result = {}
        for trace_id, records in by_trace.items():
            rounds = model_rounds(records)
            result[trace_id] = {**model_token_usage(rounds), "model_round_count": len(rounds)}
        return _CachedUsage(size, mtime_ns, ctime_ns, b"", b"", {}, result)


def _aggregate_trace_rounds(rounds: dict[int, tuple[int | None, int | None]]) -> dict:
    in_total = 0
    in_count = 0
    out_total = 0
    out_count = 0
    for inp, out in rounds.values():
        if inp is not None:
            in_total += inp
            in_count += 1
        if out is not None:
            out_total += out
            out_count += 1
    return {
        "input_tokens": {"total": in_total if in_count else None, "reported_rounds": in_count},
        "output_tokens": {"total": out_total if out_count else None, "reported_rounds": out_count},
        "model_round_count": len(rounds),
    }


def _append_usage_record(record: dict, directory: str, by_trace: dict[str, list[dict]]) -> str:
    event = record.get("runtime_event")
    if not isinstance(event, dict) or event.get("type") != "runtime_notice":
        return ""
    if event.get("stage") not in _USAGE_STAGES:
        return ""
    trace_id = str(record.get("trace_id") or "").strip()
    if trace_id:
        by_trace.setdefault(trace_id, []).append(hydrate_runtime_record(record, directory))
    return trace_id


_usage_index = _IncrementalUsageIndex(maxsize=128)
