import json
from typing import Any

from src.providers.provider_message_policy import ProviderMessagePolicy


def session_compaction_protocol_message_ids(messages: list[dict[str, Any]], *, prompt: object) -> set[int]:
    start_index = next((idx + 1 for idx, msg in enumerate(messages) if msg is prompt), 0)
    protocol_ids: set[int] = set()
    protocol_batches: set[str] = set()
    for idx in range(start_index, len(messages)):
        msg = messages[idx]
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip().lower()
        if str(msg.get("name") or "") == "compact_session_context":
            protocol_ids.add(id(msg))
            if batch_id := ProviderMessagePolicy.tool_batch_id(msg):
                protocol_batches.add(batch_id)
            continue
        if role != "assistant":
            continue
        tool_calls = msg.get("tool_calls") if isinstance(msg.get("tool_calls"), list) else []
        if not any(
            isinstance(c, dict)
            and isinstance(c.get("function"), dict)
            and c["function"].get("name") == "compact_session_context"
            for c in tool_calls
        ):
            continue
        protocol_ids.add(id(msg))
        if batch_id := ProviderMessagePolicy.tool_batch_id(msg):
            protocol_batches.add(batch_id)
            continue
        for following in messages[idx + 1 :]:
            if not isinstance(following, dict) or str(following.get("role") or "").strip().lower() not in {"tool", "function"}:
                break
            protocol_ids.add(id(following))
    if protocol_batches:
        for msg in messages[start_index:]:
            if ProviderMessagePolicy.tool_batch_id(msg) in protocol_batches:
                protocol_ids.add(id(msg))
    return protocol_ids


def compact_session_context(reason, summary, agent=None):
    try:
        if agent is None or not hasattr(agent, "_apply_session_context_compaction"):
            raise RuntimeError("compact_session_context requires an active session compaction gate")
        result = agent._apply_session_context_compaction(reason=reason, summary=summary)
        return json.dumps(result, ensure_ascii=False)
    except Exception as exc:
        return json.dumps(
            {
                "status": "exception",
                "tool": "compact_session_context",
                "error": f"{type(exc).__name__}: {exc}",
            },
            ensure_ascii=False,
        )


compact_session_context_declaration = {
    "type": "function",
    "function": {
        "name": "compact_session_context",
        "description": (
            "Replace the selected older session prefix with a durable structured checkpoint. "
            "The checkpoint is working memory for continuing the current task, not a final answer."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "Why the older session prefix can be replaced now.",
                },
                "summary": {
                    "type": "object",
                    "properties": {
                        "task_anchor": {"type": "string"},
                        "completed_facts": {"type": "array", "items": {"type": "string"}},
                        "changed_state": {"type": "array", "items": {"type": "string"}},
                        "verification": {"type": "array", "items": {"type": "string"}},
                        "failed_attempts": {"type": "array", "items": {"type": "string"}},
                        "remaining_steps": {"type": "array", "items": {"type": "string"}},
                        "immediate_next_step": {"type": "string"},
                        "critical_context": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": [
                        "task_anchor",
                        "completed_facts",
                        "changed_state",
                        "verification",
                        "failed_attempts",
                        "remaining_steps",
                        "immediate_next_step",
                        "critical_context",
                    ],
                    "additionalProperties": False,
                },
            },
            "required": ["reason", "summary"],
            "additionalProperties": False,
        },
    },
}


__all__ = [
    "compact_session_context",
    "compact_session_context_declaration",
    "session_compaction_protocol_message_ids",
]
