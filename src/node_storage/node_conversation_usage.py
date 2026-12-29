"""Cache per-trace usage from a conversation's own runtime log."""
from __future__ import annotations

import json
import os
from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock
from typing import Any

from src.native import jsonl as _native_jsonl
from src.public_gateway.pricing import PricingCatalog, default_pricing_catalog, estimate_usage_cost

from .turn_audit_reader import hydrate_runtime_record, iter_jsonl
from .turn_model_usage import model_rounds, model_token_usage

_USAGE_STAGES = {"provider_request_summary", "provider_request_completed"}
_EXTRA_USAGE_MARKERS = (b'"model', b'"cached_', b'"cache_write_', b'"reasoning_')
_EXTENDED_TOKEN_KEYS = ("cached_input_tokens", "cache_write_input_tokens", "reasoning_output_tokens")


def conversation_token_usage(
    directory: str,
    *,
    model_id: str | None = None,
    pricing_catalog: PricingCatalog | None = None,
) -> dict[str, dict]:
    path = os.path.join(directory, "runtime_events.jsonl")
    try:
        stat = os.stat(path)
    except FileNotFoundError:
        return {}
    base = _usage_index(path, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    if model_id is None and pricing_catalog is None:
        return base
    return _attach_cost_overrides(base, model_id=model_id, pricing_catalog=pricing_catalog)


def with_conversation_token_usage(
    messages: list[dict],
    directory: str,
    *,
    model_id: str | None = None,
    pricing_catalog: PricingCatalog | None = None,
) -> list[dict]:
    if not any(message["role"] in {"assistant", "agent"} for message in messages):
        return messages
    usage = conversation_token_usage(directory, model_id=model_id, pricing_catalog=pricing_catalog)
    missing = {**model_token_usage([]), "model_round_count": 0}
    return [
        {**message, "token_usage": usage.get(message.get("trace_id", ""), missing)}
        if message["role"] in {"assistant", "agent"} else message
        for message in messages
    ]


def _estimate_trace_cost(
    trace_usage: dict[str, Any],
    *,
    model_id: str | None,
    extended_tokens: dict[str, int] | None = None,
    pricing_catalog: PricingCatalog | None = None,
) -> dict[str, Any] | None:
    cleaned_model = model_id.strip() if isinstance(model_id, str) else ""
    if not cleaned_model:
        return None
    in_total = (trace_usage.get("input_tokens") or {}).get("total")
    out_total = (trace_usage.get("output_tokens") or {}).get("total")
    if in_total is None and out_total is None:
        return None
    payload: dict[str, int] = {}
    if in_total is not None:
        payload["input_tokens"] = in_total
    if out_total is not None:
        payload["output_tokens"] = out_total
    if extended_tokens:
        for key in _EXTENDED_TOKEN_KEYS:
            if extended_tokens.get(key, 0) > 0:
                payload[key] = extended_tokens[key]
    catalog = pricing_catalog if pricing_catalog is not None else default_pricing_catalog()
    return estimate_usage_cost(payload, cleaned_model, catalog).to_dict()


def _attach_cost_overrides(
    usage_by_trace: dict[str, dict],
    *,
    model_id: str | None,
    pricing_catalog: PricingCatalog | None,
) -> dict[str, dict]:
    updated: dict[str, dict] = {}
    for trace_id, item in usage_by_trace.items():
        existing_cost = item.get("cost")
        effective_model = model_id or (existing_cost.get("model_id") if isinstance(existing_cost, dict) else None)
        extended = existing_cost.get("usage") if isinstance(existing_cost, dict) else None
        cost = _estimate_trace_cost(
            item,
            model_id=effective_model,
            extended_tokens=extended if isinstance(extended, dict) else None,
            pricing_catalog=pricing_catalog,
        )
        if cost is not None:
            updated[trace_id] = {**item, "cost": cost}
        else:
            updated[trace_id] = item
    return updated


@dataclass(frozen=True)
class _CachedUsage:
    size: int
    mtime_ns: int
    ctime_ns: int
    head: bytes
    tail: bytes
    rounds_by_trace: dict[str, dict[int, tuple[int | None, int | None]]]
    models_by_trace: dict[str, str]
    extended_by_trace: dict[str, dict[int, dict[str, int]]]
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
        start_offset = prev.size if can_append else 0
        incremental, _, head, tail, delta_entries = _native_jsonl.extract_runtime_usage_incremental(
            path,
            size,
            start_offset,
            prev.head if can_append else None,
            prev.tail if can_append else None,
        )
        if incremental and prev is not None:
            if not delta_entries:
                return _CachedUsage(
                    size, mtime_ns, ctime_ns, bytes(head), bytes(tail),
                    prev.rounds_by_trace, prev.models_by_trace, prev.extended_by_trace, prev.result,
                )
            rounds_by_trace = {tid: dict(rounds) for tid, rounds in prev.rounds_by_trace.items()}
            models_by_trace = dict(prev.models_by_trace)
            extended_by_trace = {tid: dict(ext) for tid, ext in prev.extended_by_trace.items()}
            result = dict(prev.result)
            delta_scan_offset = start_offset
        else:
            rounds_by_trace = {}
            models_by_trace = {}
            extended_by_trace = {}
            result = {}
            delta_scan_offset = 0

        dirty_traces: set[str] = set()
        for trace_id, request_index, is_completed, input_tokens, output_tokens in delta_entries:
            rounds = rounds_by_trace.setdefault(trace_id, {})
            if is_completed:
                rounds[request_index] = (input_tokens, output_tokens)
            else:
                rounds.setdefault(request_index, (None, None))
            dirty_traces.add(trace_id)

        _extract_delta_model_metadata(path, delta_scan_offset, size, models_by_trace, extended_by_trace, dirty_traces)

        for trace_id in dirty_traces:
            if trace_id in rounds_by_trace:
                result[trace_id] = _aggregate_trace_rounds(
                    rounds_by_trace[trace_id],
                    model_id=models_by_trace.get(trace_id),
                    extended_rounds=extended_by_trace.get(trace_id),
                )
        return _CachedUsage(
            size, mtime_ns, ctime_ns, bytes(head), bytes(tail),
            rounds_by_trace, models_by_trace, extended_by_trace, result,
        )

    def _scan_python(self, path: str, size: int, mtime_ns: int, ctime_ns: int) -> _CachedUsage:
        by_trace: dict[str, list[dict]] = {}
        directory = os.path.dirname(path)
        for record in iter_jsonl(path):
            _append_usage_record(record, directory, by_trace)
        result = {}
        for trace_id, records in by_trace.items():
            rounds = model_rounds(records)
            base = {**model_token_usage(rounds), "model_round_count": len(rounds)}
            trace_model, ext_totals = _extract_rounds_cost_context(rounds)
            cost = _estimate_trace_cost(base, model_id=trace_model, extended_tokens=ext_totals)
            if cost is not None:
                base["cost"] = cost
            result[trace_id] = base
        return _CachedUsage(size, mtime_ns, ctime_ns, b"", b"", {}, {}, {}, result)


def _extract_payload_model(payload: dict[str, Any] | None) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in ("model", "model_id", "modelId"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _extract_rounds_cost_context(rounds: list[dict[str, Any]]) -> tuple[str | None, dict[str, int]]:
    detected_model: str | None = None
    extended = {key: 0 for key in _EXTENDED_TOKEN_KEYS}
    for item in rounds:
        for section in (item.get("response"), item.get("request")):
            candidate = _extract_payload_model(section)
            if candidate:
                detected_model = candidate
        response = item.get("response")
        usage = response.get("usage") if isinstance(response, dict) else None
        if isinstance(usage, dict):
            for key in _EXTENDED_TOKEN_KEYS:
                val = usage.get(key)
                if type(val) is int and val >= 0:
                    extended[key] += val
    return detected_model, extended


def _extract_delta_model_metadata(
    path: str,
    start_offset: int,
    size: int,
    models_by_trace: dict[str, str],
    extended_by_trace: dict[str, dict[int, dict[str, int]]],
    dirty_traces: set[str],
) -> None:
    if size <= start_offset:
        return
    with open(path, "rb") as handle:
        handle.seek(start_offset)
        chunk = handle.read(size - start_offset)
    if not any(marker in chunk for marker in _EXTRA_USAGE_MARKERS):
        return
    directory = os.path.dirname(path)
    for raw_line in chunk.splitlines():
        if not raw_line or not any(marker in raw_line for marker in _EXTRA_USAGE_MARKERS):
            continue
        try:
            record = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(record, dict):
            continue
        event = record.get("runtime_event")
        if not isinstance(event, dict) or event.get("type") != "runtime_notice" or event.get("stage") not in _USAGE_STAGES:
            continue
        trace_id = str(record.get("trace_id") or "").strip()
        if not trace_id:
            continue
        hydrated = hydrate_runtime_record(record, directory)
        stage = str(event.get("stage") or "")
        payload = (
            hydrated.get("provider_request_summary")
            if stage == "provider_request_summary"
            else hydrated.get("provider_request_completion")
        )
        if not isinstance(payload, dict):
            raw_msg = event.get("message_artifact", event.get("message"))
            if isinstance(raw_msg, dict):
                payload = raw_msg
            elif isinstance(raw_msg, str):
                try:
                    decoded = json.loads(raw_msg)
                    payload = decoded if isinstance(decoded, dict) else {}
                except json.JSONDecodeError:
                    payload = {}
            else:
                payload = {}
        detected = _extract_payload_model(payload) or _extract_payload_model(event)
        if detected:
            models_by_trace[trace_id] = detected
            dirty_traces.add(trace_id)
        if stage == "provider_request_completed":
            req_idx = payload.get("request_index")
            usage = payload.get("usage")
            if type(req_idx) is int and isinstance(usage, dict):
                ext_values = {
                    key: usage[key] for key in _EXTENDED_TOKEN_KEYS
                    if type(usage.get(key)) is int and usage[key] >= 0
                }
                if ext_values:
                    extended_by_trace.setdefault(trace_id, {})[req_idx] = ext_values
                    dirty_traces.add(trace_id)


def _aggregate_trace_rounds(
    rounds: dict[int, tuple[int | None, int | None]],
    *,
    model_id: str | None = None,
    extended_rounds: dict[int, dict[str, int]] | None = None,
) -> dict:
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
    result: dict[str, Any] = {
        "input_tokens": {"total": in_total if in_count else None, "reported_rounds": in_count},
        "output_tokens": {"total": out_total if out_count else None, "reported_rounds": out_count},
        "model_round_count": len(rounds),
    }
    ext_totals = {key: 0 for key in _EXTENDED_TOKEN_KEYS}
    if extended_rounds:
        for values in extended_rounds.values():
            for key in _EXTENDED_TOKEN_KEYS:
                ext_totals[key] += values.get(key, 0)
    cost = _estimate_trace_cost(result, model_id=model_id, extended_tokens=ext_totals)
    if cost is not None:
        result["cost"] = cost
    return result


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
