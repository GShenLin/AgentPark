"""Batch-scoped exchange grouping and internal-tool protection for tool context compaction."""
from __future__ import annotations

from typing import Any

from src.providers.provider_message_policy import ProviderMessagePolicy


def tool_calls_include_internal(
    tool_calls: object,
    internal_tool_names: set[str] | frozenset[str],
) -> bool:
    if not isinstance(tool_calls, list) or not tool_calls:
        return False
    names = [
        str(fn.get("name") or "").strip()
        for item in tool_calls
        if isinstance(item, dict)
        for fn in (item.get("function"),)
        if isinstance(fn, dict) and str(fn.get("name") or "").strip()
    ]
    return bool(names) and any(name in internal_tool_names for name in names)


def parts_include_function_call(parts: object) -> bool:
    return isinstance(parts, list) and any(isinstance(part, dict) and "functionCall" in part for part in parts)


def message_tool_names(message: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    direct_name = str(message.get("name") or "").strip()
    if direct_name:
        names.add(direct_name)
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list):
        for item in tool_calls:
            fn = item.get("function") if isinstance(item, dict) else None
            if isinstance(fn, dict):
                name = str(fn.get("name") or "").strip()
                if name:
                    names.add(name)
    parts = message.get("parts")
    if isinstance(parts, list):
        for part in parts:
            fn_call = part.get("functionCall") if isinstance(part, dict) else None
            if isinstance(fn_call, dict):
                name = str(fn_call.get("name") or "").strip()
                if name:
                    names.add(name)
    return names


def protected_internal_exchange_indices(
    messages: list[dict[str, Any]],
    internal_tool_names: set[str] | frozenset[str],
) -> set[int]:
    protected_batches: set[str] = set()
    protected_indices: set[int] = set()

    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        if not (message_tool_names(message) & internal_tool_names):
            continue
        protected_indices.add(index)
        batch_id = ProviderMessagePolicy.tool_batch_id(message)
        if batch_id:
            protected_batches.add(batch_id)
            continue
        if str(message.get("role") or "").strip().lower() == "assistant":
            for next_index in range(index + 1, len(messages)):
                following = messages[next_index]
                if not isinstance(following, dict) or ProviderMessagePolicy.tool_batch_id(following):
                    break
                role = str(following.get("role") or "").strip().lower()
                if role in {"tool", "function"} or ProviderMessagePolicy.is_tool_warning_message(following):
                    protected_indices.add(next_index)
                    continue
                break

    if protected_batches:
        for index, message in enumerate(messages):
            if ProviderMessagePolicy.tool_batch_id(message) in protected_batches:
                protected_indices.add(index)
    return protected_indices


def tool_exchange_candidate_groups(
    messages: list[dict[str, Any]],
    candidate_map: dict[str, int],
    *,
    message_tool_call_ids: Any,
) -> list[set[str]]:
    groups: list[set[str]] = []
    by_batch: dict[str, set[str]] = {}
    index_to_candidate: dict[int, str] = {}
    for candidate_id, candidate_index in candidate_map.items():
        if not isinstance(candidate_index, int) or candidate_index < 0 or candidate_index >= len(messages):
            continue
        message = messages[candidate_index]
        if not isinstance(message, dict):
            continue
        index_to_candidate[candidate_index] = candidate_id
        batch_id = ProviderMessagePolicy.tool_batch_id(message)
        if batch_id:
            by_batch.setdefault(batch_id, set()).add(candidate_id)

    groups.extend(by_batch.values())

    for assistant_index, assistant_id in sorted(index_to_candidate.items()):
        assistant = messages[assistant_index]
        if ProviderMessagePolicy.tool_batch_id(assistant):
            continue
        if str(assistant.get("role") or "").strip().lower() != "assistant":
            continue
        call_ids = message_tool_call_ids(assistant)
        if not call_ids:
            continue
        group = {assistant_id}
        receipt_ids: set[str] = set()
        for next_index in range(assistant_index + 1, len(messages)):
            following = messages[next_index]
            if not isinstance(following, dict) or ProviderMessagePolicy.tool_batch_id(following):
                break
            role = str(following.get("role") or "").strip().lower()
            if role in {"tool", "function"}:
                tool_call_id = str(following.get("tool_call_id") or following.get("call_id") or "").strip()
                if tool_call_id in call_ids and next_index in index_to_candidate:
                    group.add(index_to_candidate[next_index])
                    receipt_id = ProviderMessagePolicy.tool_receipt_id(following)
                    if receipt_id:
                        receipt_ids.add(receipt_id)
                continue
            if ProviderMessagePolicy.is_tool_warning_for_receipt_ids(following, receipt_ids):
                if next_index in index_to_candidate:
                    group.add(index_to_candidate[next_index])
                continue
            break
        groups.append(group)
    return groups
