"""Lightweight live plan checklist tool driving the WebUI plan activity block."""
from __future__ import annotations

from typing import Any

from src.tool.tool_json_response import tool_json_payload

PLAN_STATUSES = frozenset({"pending", "in_progress", "completed"})
PLAN_PRIORITIES = frozenset({"low", "medium", "high"})
MAX_PLAN_ENTRIES = 20
MAX_CONTENT_CHARS = 500


def normalize_plan_entries(entries: object) -> list[dict[str, str]]:
    if not isinstance(entries, list) or not entries:
        raise ValueError("entries must be a non-empty array of plan steps.")
    if len(entries) > MAX_PLAN_ENTRIES:
        raise ValueError(f"entries supports at most {MAX_PLAN_ENTRIES} steps.")

    normalized: list[dict[str, str]] = []
    for index, raw in enumerate(entries, 1):
        if not isinstance(raw, dict):
            raise ValueError(f"entries[{index - 1}] must be an object.")
        content = raw.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError(f"entries[{index - 1}].content must be a non-empty string.")
        cleaned_content = content.strip()
        if len(cleaned_content) > MAX_CONTENT_CHARS:
            raise ValueError(f"entries[{index - 1}].content must be at most {MAX_CONTENT_CHARS} characters.")

        status = raw.get("status")
        if not isinstance(status, str) or status.strip().lower() not in PLAN_STATUSES:
            raise ValueError(
                f"entries[{index - 1}].status must be one of {sorted(PLAN_STATUSES)}."
            )
        normalized_status = status.strip().lower()

        raw_priority = raw.get("priority", "medium")
        if raw_priority is None or raw_priority == "":
            normalized_priority = "medium"
        elif isinstance(raw_priority, str) and raw_priority.strip().lower() in PLAN_PRIORITIES:
            normalized_priority = raw_priority.strip().lower()
        else:
            raise ValueError(
                f"entries[{index - 1}].priority must be one of {sorted(PLAN_PRIORITIES)}."
            )

        normalized.append({
            "content": cleaned_content,
            "status": normalized_status,
            "priority": normalized_priority,
        })
    return normalized


def update_plan(entries: list[dict[str, Any]], agent: object | None = None) -> str:
    try:
        normalized = normalize_plan_entries(entries)
    except ValueError as exc:
        return tool_json_payload({"status": "error", "tool": "update_plan", "error": str(exc)})

    if agent is not None:
        setattr(agent, "_agentpark_plan_entries", [dict(item) for item in normalized])
        callback = getattr(agent, "tool_event_callback", None)
        if callable(callback):
            provider = str(getattr(agent, "provider_name", "") or "").strip() or "agent"
            callback({
                "type": "plan_update",
                "provider": provider,
                "entries": [dict(item) for item in normalized],
            })

    completed = sum(1 for item in normalized if item["status"] == "completed")
    in_progress = sum(1 for item in normalized if item["status"] == "in_progress")
    pending = sum(1 for item in normalized if item["status"] == "pending")
    return tool_json_payload({
        "status": "ok",
        "tool": "update_plan",
        "total": len(normalized),
        "completed": completed,
        "in_progress": in_progress,
        "pending": pending,
    })


update_plan.tool_timeout_seconds = 5


update_plan_declaration = {
    "type": "function",
    "function": {
        "name": "update_plan",
        "description": (
            "Publish or replace the live step-by-step execution checklist shown to the user in the WebUI. "
            "Use for multi-step tasks (3+ distinct steps) to make progress transparent: send the full ordered "
            "list on each update, keep active step(s) as 'in_progress', mark finished steps 'completed', and "
            "mark all steps 'completed' before the final reply. Skip for trivial 1-2 step requests."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "entries": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_PLAN_ENTRIES,
                    "description": "Full ordered checklist replacing any previous plan.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "content": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": MAX_CONTENT_CHARS,
                                "description": "Short imperative step description.",
                            },
                            "status": {
                                "type": "string",
                                "enum": ["pending", "in_progress", "completed"],
                            },
                            "priority": {
                                "type": "string",
                                "enum": ["low", "medium", "high"],
                                "default": "medium",
                            },
                        },
                        "required": ["content", "status"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["entries"],
            "additionalProperties": False,
        },
    },
}


__all__ = [
    "MAX_PLAN_ENTRIES",
    "PLAN_PRIORITIES",
    "PLAN_STATUSES",
    "normalize_plan_entries",
    "update_plan",
    "update_plan_declaration",
]
