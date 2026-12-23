"""Request-view deterministic elision of superseded or blocked write_file/apply_patch payloads."""
from __future__ import annotations

import json
import os
from typing import Any

_WRITE_ARG_FIELD = {
    "write_file": "content",
    "apply_patch": "patch",
}
_PATH_TOOLS = frozenset({"read_file", "write_file", "apply_patch"})
_BLOCKED_STATUSES = frozenset({"blocked", "error", "rejected", "exception"})


def _norm_path(raw: object) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    return os.path.normcase(text.replace("\\", "/"))


def _parse_args(raw: object) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None
    return None


def _tool_result_failed(message: dict[str, Any]) -> bool:
    content = message.get("content")
    if isinstance(content, str):
        try:
            parsed = json.loads(content)
            if isinstance(parsed, dict):
                return str(parsed.get("status") or "").strip().lower() in _BLOCKED_STATUSES
        except Exception:
            pass
    return False


def elide_superseded_write_payloads(
    messages: list[dict[str, Any]],
    *,
    keep_latest: int = 2,
    min_chars: int = 400,
) -> list[dict[str, Any]]:
    """Elide superseded or failed historical write_file/apply_patch arguments in the outbound view only.

    Never mutates input dicts or persisted JSONL history. Uses deterministic placeholders so
    prompt KV cache remains stable once a historical write is elided.
    """
    if not isinstance(messages, list) or len(messages) < 2:
        return list(messages) if isinstance(messages, list) else []

    failed_call_ids: set[str] = set()
    # Track every path touch position (msg_idx, tc_idx) and write positions in order.
    last_touch_by_path: dict[str, tuple[int, int]] = {}
    write_positions: list[tuple[int, int, str, str]] = []  # (msg_idx, tc_idx, call_id, norm_path)

    for m_idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip().lower()
        if role == "tool":
            cid = str(msg.get("tool_call_id") or "").strip()
            if cid and _tool_result_failed(msg):
                failed_call_ids.add(cid)
            continue
        if role != "assistant":
            continue
        tool_calls = msg.get("tool_calls")
        if not isinstance(tool_calls, list):
            continue
        for tc_idx, call in enumerate(tool_calls):
            if not isinstance(call, dict):
                continue
            fn = call.get("function")
            if not isinstance(fn, dict):
                continue
            name = str(fn.get("name") or "").strip()
            if name not in _PATH_TOOLS:
                continue
            args = _parse_args(fn.get("arguments"))
            if not args:
                continue
            path_key = _norm_path(args.get("file_path") or args.get("path"))
            if path_key:
                last_touch_by_path[path_key] = (m_idx, tc_idx)
            if name in _WRITE_ARG_FIELD:
                cid = str(call.get("id") or "").strip()
                write_positions.append((m_idx, tc_idx, cid, path_key))

    if not write_positions:
        return list(messages)

    protected_recent = {(m_idx, tc_idx) for m_idx, tc_idx, _, _ in write_positions[-max(0, keep_latest):]}
    elide_reasons: dict[tuple[int, int], str] = {}
    for m_idx, tc_idx, cid, path_key in write_positions:
        if cid and cid in failed_call_ids:
            elide_reasons[(m_idx, tc_idx)] = "write was blocked/failed"
            continue
        if (m_idx, tc_idx) in protected_recent:
            continue
        if path_key and last_touch_by_path.get(path_key, (m_idx, tc_idx)) > (m_idx, tc_idx):
            elide_reasons[(m_idx, tc_idx)] = "superseded by later read/write"

    if not elide_reasons:
        return list(messages)

    output: list[dict[str, Any]] = []
    for m_idx, msg in enumerate(messages):
        if not isinstance(msg, dict) or not any(k[0] == m_idx for k in elide_reasons):
            output.append(msg)
            continue
        msg_copy = dict(msg)
        new_calls: list[Any] = []
        for tc_idx, call in enumerate(msg.get("tool_calls") or []):
            reason = elide_reasons.get((m_idx, tc_idx))
            if not reason or not isinstance(call, dict):
                new_calls.append(call)
                continue
            fn = call.get("function")
            if not isinstance(fn, dict):
                new_calls.append(call)
                continue
            name = str(fn.get("name") or "").strip()
            field = _WRITE_ARG_FIELD.get(name)
            args = _parse_args(fn.get("arguments"))
            if not field or not args or not isinstance(args.get(field), str) or len(args[field]) < min_chars:
                new_calls.append(call)
                continue
            orig_len = len(args[field])
            path_label = str(args.get("file_path") or args.get("path") or "<unknown>")
            new_args = dict(args)
            new_args[field] = f"<elided {name} payload ({orig_len:,} chars) for {path_label}: {reason}>"
            call_copy = dict(call)
            fn_copy = dict(fn)
            fn_copy["arguments"] = json.dumps(new_args, ensure_ascii=False)
            call_copy["function"] = fn_copy
            new_calls.append(call_copy)
        msg_copy["tool_calls"] = new_calls
        output.append(msg_copy)
    return output


__all__ = ["elide_superseded_write_payloads"]
