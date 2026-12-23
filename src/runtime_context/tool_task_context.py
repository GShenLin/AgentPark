"""Authoritative per-run runtime tool-task state projection for model requests."""
from __future__ import annotations

import json
from typing import Any

from src.providers.provider_message_policy import ProviderMessagePolicy
from src.tool.tool_tasks import runtime_tool_tasks_snapshot


RUNTIME_TOOL_TASKS_TAG = "runtime_tool_tasks"
RUNTIME_TOOL_TASKS_MARKER = "<!-- agentpark:runtime_tool_tasks -->"
RUNTIME_TOOL_TASKS_PREFIX = f"<{RUNTIME_TOOL_TASKS_TAG}>"
RUNTIME_TOOL_TASKS_SUFFIX = f"</{RUNTIME_TOOL_TASKS_TAG}>"
_CHECKPOINT_PREFIXES = (
    "[Tool Context Summary]",
    "[Session Context Checkpoint]",
)


def is_runtime_tool_tasks_text(value: object) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text.startswith(RUNTIME_TOOL_TASKS_MARKER):
        return False
    body = text[len(RUNTIME_TOOL_TASKS_MARKER) :].lstrip()
    return body.startswith(RUNTIME_TOOL_TASKS_PREFIX) and body.endswith(RUNTIME_TOOL_TASKS_SUFFIX)


def render_runtime_tool_tasks_context(agent: object, *, snapshot: dict[str, Any] | None = None) -> str:
    resolved = snapshot if isinstance(snapshot, dict) else runtime_tool_tasks_snapshot(agent)
    payload = json.dumps(
        {
            "active_tasks": list(resolved.get("active_tasks") or []),
            "unread_finished_tasks": list(resolved.get("unread_finished_tasks") or []),
            "finished_tasks": list(resolved.get("finished_tasks") or []),
            "finished_tasks_truncated": bool(resolved.get("finished_tasks_truncated")),
            "omitted_finished_task_count": int(resolved.get("omitted_finished_task_count") or 0),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return "\n".join(
        [
            RUNTIME_TOOL_TASKS_MARKER,
            RUNTIME_TOOL_TASKS_PREFIX,
            "Authoritative live tool-task lifecycle state for this Agent run. This runtime state overrides any "
            "task_id or active-task claims in [Tool Context Summary], [Session Context Checkpoint], or earlier text.",
            "active_tasks is the complete list of currently running tasks; unread_finished_tasks is the complete "
            "list of finished tracked tasks whose final result has not been delivered yet (call read_tool_task once "
            "to fetch it). finished_tasks lists the most recent already-delivered finished tracked tasks "
            "(if omitted_finished_task_count > 0, older delivered entries are omitted from this window). "
            "No task outside active_tasks is running, and no task outside unread_finished_tasks has an unread final "
            "result: do not wait_tool_task, read_tool_task, or stop_tool_task on unlisted task_ids, and do not start "
            "a duplicate exclusive task while a matching task is in active_tasks.",
            payload,
            RUNTIME_TOOL_TASKS_SUFFIX,
        ]
    )


def refresh_tool_task_messages(agent: object, messages: list, *, responses: bool = False) -> list:
    """Replace stale runtime-owned tool-task snapshots without mutating user, assistant, or tool messages."""
    cleaned, stripped_runtime_snapshot = _strip_runtime_tool_tasks(messages)
    snapshot = runtime_tool_tasks_snapshot(agent)
    has_tracked_tasks = bool(
        snapshot.get("active_tasks")
        or snapshot.get("unread_finished_tasks")
        or snapshot.get("finished_tasks")
    )
    if not (
        has_tracked_tasks
        or stripped_runtime_snapshot
        or _compaction_gate_active(agent)
        or _has_compaction_checkpoint(cleaned)
    ):
        return cleaned

    context = render_runtime_tool_tasks_context(agent, snapshot=snapshot)
    if responses:
        item: dict[str, Any] = {
            "type": "message",
            "role": "developer",
            "status": "completed",
            "content": [{"type": "input_text", "text": context}],
        }
    else:
        policy = ProviderMessagePolicy.from_config(getattr(agent, "config", None))
        item = policy.runtime_instruction_message(context)
    return [*cleaned, item]


def _is_runtime_instruction_message(message: object) -> bool:
    if not isinstance(message, dict):
        return False
    msg_type = str(message.get("type") or "").strip().lower()
    if msg_type and msg_type != "message":
        return False
    return ProviderMessagePolicy.is_instruction_message(message)


def _strip_runtime_tool_tasks(messages: object) -> tuple[list, bool]:
    cleaned: list[Any] = []
    stripped_any = False
    for message in messages if isinstance(messages, list) else []:
        if not _is_runtime_instruction_message(message):
            cleaned.append(message)
            continue
        content = message.get("content")
        if is_runtime_tool_tasks_text(content):
            stripped_any = True
            continue
        if isinstance(content, list):
            parts = [
                part
                for part in content
                if not (isinstance(part, dict) and is_runtime_tool_tasks_text(part.get("text")))
            ]
            if len(parts) != len(content):
                stripped_any = True
                if content and not parts:
                    continue
                message = {**message, "content": parts}
        cleaned.append(message)
    return cleaned, stripped_any


def _compaction_gate_active(agent: object) -> bool:
    for attr in ("_tool_context_compaction_gate_active_now", "_session_context_compaction_active_now"):
        check = getattr(agent, attr, None)
        if callable(check) and bool(check()):
            return True
    return False


def _has_compaction_checkpoint(messages: list) -> bool:
    for message in messages:
        if not _is_runtime_instruction_message(message):
            continue
        content = message.get("content")
        if isinstance(content, str) and content.lstrip().startswith(_CHECKPOINT_PREFIXES):
            return True
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                text = part.get("text")
                if isinstance(text, str) and text.lstrip().startswith(_CHECKPOINT_PREFIXES):
                    return True
    return False


__all__ = [
    "RUNTIME_TOOL_TASKS_MARKER",
    "RUNTIME_TOOL_TASKS_PREFIX",
    "RUNTIME_TOOL_TASKS_SUFFIX",
    "RUNTIME_TOOL_TASKS_TAG",
    "is_runtime_tool_tasks_text",
    "refresh_tool_task_messages",
    "render_runtime_tool_tasks_context",
]
