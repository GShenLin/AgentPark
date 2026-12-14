"""Model-facing tool declarations for lightweight in-node subagents."""
from __future__ import annotations

from typing import Any

from src.runtime_cancellation import cancel_source_from_agent
from src.subagent_defaults import load_subagent_defaults
from src.tool.subagent_runtime import (
    DEFAULT_TIMEOUT_SEC,
    MAX_BATCH_SIZE,
    MAX_CONCURRENCY,
    MAX_TIMEOUT_SEC,
    execute_subagent,
    execute_subagents,
    parse_subagent_spec,
)
from src.tool.tool_json_response import tool_json_payload
from src.tool.tool_tasks import report_tool_progress


def run_subagent(
    role: str,
    task: str,
    mode: str = "research",
    context: str = "",
    model: str = "",
    timeout_sec: int | None = None,
    agent: object | None = None,
) -> str:
    if agent is None:
        return tool_json_payload({"status": "error", "tool": "run_subagent", "error": "Parent agent context is required."})
    defaults = load_subagent_defaults()
    resolved_timeout = defaults.get("timeout_sec", DEFAULT_TIMEOUT_SEC) if timeout_sec is None else timeout_sec
    try:
        spec = parse_subagent_spec(
            role=role,
            task=task,
            mode=mode,
            context=context,
            model=model,
            timeout_sec=resolved_timeout,
        )
    except ValueError as exc:
        return tool_json_payload({"status": "error", "tool": "run_subagent", "error": str(exc)})

    report_tool_progress({"state": "running", "role": spec.role, "mode": spec.mode})
    result = execute_subagent(spec, parent_agent=agent, cancel_source=cancel_source_from_agent(agent))
    return tool_json_payload({"tool": "run_subagent", **result})


def run_subagents(
    tasks: list[dict[str, Any]],
    max_concurrency: int | None = None,
    timeout_sec: int | None = None,
    agent: object | None = None,
) -> str:
    if agent is None:
        return tool_json_payload({"status": "error", "tool": "run_subagents", "error": "Parent agent context is required."})
    if not isinstance(tasks, list) or not tasks:
        return tool_json_payload({"status": "error", "tool": "run_subagents", "error": "tasks must be a non-empty array."})
    if len(tasks) > MAX_BATCH_SIZE:
        return tool_json_payload({
            "status": "error",
            "tool": "run_subagents",
            "error": f"tasks supports at most {MAX_BATCH_SIZE} subagents per call.",
        })
    defaults = load_subagent_defaults()
    resolved_concurrency = defaults.get("max_concurrency", MAX_CONCURRENCY) if max_concurrency is None else max_concurrency
    resolved_timeout = defaults.get("timeout_sec", DEFAULT_TIMEOUT_SEC) if timeout_sec is None else timeout_sec
    if isinstance(resolved_concurrency, bool) or not isinstance(resolved_concurrency, int) or not 1 <= resolved_concurrency <= MAX_BATCH_SIZE:
        return tool_json_payload({
            "status": "error",
            "tool": "run_subagents",
            "error": f"max_concurrency must be an integer between 1 and {MAX_BATCH_SIZE}.",
        })

    specs = []
    try:
        for index, raw in enumerate(tasks):
            if not isinstance(raw, dict):
                raise ValueError(f"tasks[{index}] must be an object.")
            specs.append(
                parse_subagent_spec(
                    role=raw.get("role"),
                    task=raw.get("task"),
                    mode=raw.get("mode", "research"),
                    context=raw.get("context", ""),
                    model=raw.get("model", ""),
                    timeout_sec=raw.get("timeout_sec", resolved_timeout),
                )
            )
    except ValueError as exc:
        return tool_json_payload({"status": "error", "tool": "run_subagents", "error": str(exc)})

    summary = execute_subagents(
        specs,
        parent_agent=agent,
        cancel_source=cancel_source_from_agent(agent),
        max_concurrency=resolved_concurrency,
    )
    return tool_json_payload({"tool": "run_subagents", **summary})


run_subagent.tool_timeout_seconds = 60
run_subagents.tool_timeout_seconds = 60


run_subagent_declaration = {
    "type": "function",
    "function": {
        "name": "run_subagent",
        "description": (
            "Run one lightweight in-process subagent in an isolated context window to keep the main conversation clean. "
            "Use mode='research' (default, strictly read-only: read_file, rg_search_text, rg_list_files, view_image) "
            "for broad codebase surveys or multi-file investigations; use mode='worker' for isolated implementation or "
            "verification subtasks. Subagents cannot spawn nested subagents. If a subagent runs past the reporting "
            "interval, continue with wait_tool_task rather than re-running it."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "role": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 120,
                    "description": "Short 2-5 word role title differentiating the subagent (e.g. 'Codebase Researcher').",
                },
                "task": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Self-contained task instructions and what structured findings to return.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["research", "worker"],
                    "default": "research",
                    "description": "'research' grants strictly read-only tools; 'worker' grants workspace edit and shell tools.",
                },
                "context": {
                    "type": "string",
                    "description": "Optional brief background context needed by the subagent (it does not see parent chat history).",
                },
                "model": {
                    "type": "string",
                    "description": "Optional model ID override on the same provider (leave empty to inherit parent model).",
                },
                "timeout_sec": {
                    "type": "integer",
                    "minimum": 5,
                    "maximum": MAX_TIMEOUT_SEC,
                    "default": DEFAULT_TIMEOUT_SEC,
                    "description": f"Hard timeout in seconds for this subagent (default {DEFAULT_TIMEOUT_SEC}, max {MAX_TIMEOUT_SEC}).",
                },
            },
            "required": ["role", "task"],
            "additionalProperties": False,
        },
    },
}


run_subagents_declaration = {
    "type": "function",
    "function": {
        "name": "run_subagents",
        "description": (
            "Fan out 1 to 8 independent lightweight in-process subagents in parallel and aggregate their results in order. "
            "Ideal for parallel read-only codebase exploration across separate modules, files, or review angles without "
            "polluting the parent context. Defaults to mode='research' (read-only) per task."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_BATCH_SIZE,
                    "description": "Independent subagent assignments executed concurrently.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "role": {"type": "string", "minLength": 1, "maxLength": 120},
                            "task": {"type": "string", "minLength": 1},
                            "mode": {"type": "string", "enum": ["research", "worker"], "default": "research"},
                            "context": {"type": "string"},
                            "model": {"type": "string"},
                            "timeout_sec": {"type": "integer", "minimum": 5, "maximum": MAX_TIMEOUT_SEC},
                        },
                        "required": ["role", "task"],
                        "additionalProperties": False,
                    },
                },
                "max_concurrency": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_BATCH_SIZE,
                    "default": MAX_CONCURRENCY,
                    "description": f"Maximum subagents running at the same time (1 to {MAX_BATCH_SIZE}; defaults to Project Settings subagentDefaults or {MAX_CONCURRENCY}).",
                },
                "timeout_sec": {
                    "type": "integer",
                    "minimum": 5,
                    "maximum": MAX_TIMEOUT_SEC,
                    "default": DEFAULT_TIMEOUT_SEC,
                    "description": f"Default per-subagent timeout in seconds (default {DEFAULT_TIMEOUT_SEC}).",
                },
            },
            "required": ["tasks"],
            "additionalProperties": False,
        },
    },
}


__all__ = [
    "run_subagent",
    "run_subagent_declaration",
    "run_subagents",
    "run_subagents_declaration",
]
