"""Data contracts, validation, and system prompt construction for in-node subagents."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from src.runtime_context.agent_runtime_context import AgentRuntimeContext

SUBAGENT_MODES = frozenset({"research", "worker"})
MAX_SUBAGENT_DEPTH = 1
MAX_BATCH_SIZE = 8
MAX_CONCURRENCY = 4
DEFAULT_TIMEOUT_SEC = 180
MAX_TIMEOUT_SEC = 600
MAX_OUTPUT_CHARS = 24_000

RESEARCH_TOOL_MODULES = ("file_read_tools", "rg_tools", "image_tools")
WORKER_TOOL_MODULES = (
    "file_read_tools",
    "rg_tools",
    "image_tools",
    "apply_patch_tool",
    "console_tools",
    "console_session_tools",
)


@dataclass(frozen=True)
class SubagentSpec:
    role: str
    task: str
    mode: str = "research"
    context: str = ""
    model: str = ""
    timeout_sec: int = DEFAULT_TIMEOUT_SEC


def parse_subagent_spec(
    *,
    role: object,
    task: object,
    mode: object = "research",
    context: object = "",
    model: object = "",
    timeout_sec: object = DEFAULT_TIMEOUT_SEC,
) -> SubagentSpec:
    if not isinstance(role, str) or not role.strip():
        raise ValueError("role must be a non-empty string.")
    if len(role.strip()) > 120:
        raise ValueError("role must be at most 120 characters.")
    if not isinstance(task, str) or not task.strip():
        raise ValueError("task must be a non-empty string.")
    if not isinstance(mode, str) or mode.strip().lower() not in SUBAGENT_MODES:
        raise ValueError(f"mode must be one of {sorted(SUBAGENT_MODES)}.")
    if context is None:
        cleaned_context = ""
    elif isinstance(context, str):
        cleaned_context = context.strip()
    else:
        raise ValueError("context must be a string.")
    if model is None:
        cleaned_model = ""
    elif isinstance(model, str):
        cleaned_model = model.strip()
    else:
        raise ValueError("model must be a string.")
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)):
        raise ValueError(f"timeout_sec must be a number between 5 and {MAX_TIMEOUT_SEC}.")
    resolved_timeout = int(timeout_sec)
    if not 5 <= resolved_timeout <= MAX_TIMEOUT_SEC:
        raise ValueError(f"timeout_sec must be between 5 and {MAX_TIMEOUT_SEC}.")

    return SubagentSpec(
        role=role.strip(),
        task=task.strip(),
        mode=mode.strip().lower(),
        context=cleaned_context,
        model=cleaned_model,
        timeout_sec=resolved_timeout,
    )


def build_subagent_system_prompt(spec: SubagentSpec, parent_ctx: AgentRuntimeContext) -> str:
    lines = [
        f"You are an ephemeral in-node subagent acting as: {spec.role}.",
        "You work in an isolated context on behalf of a parent agent and return a single concise, high-signal final report.",
    ]
    if spec.mode == "research":
        lines.append(
            "Mode: READ-ONLY RESEARCH. You may only inspect files, search text, list files, and view images. "
            "Do not attempt to edit files or run commands. Cite exact file paths and line numbers for every finding."
        )
    else:
        lines.append(
            "Mode: ISOLATED WORKER. Execute the assigned task directly within the workspace, verify your changes, "
            "and report exact modified files, commands run, and verification results."
        )
    if parent_ctx.working_path:
        lines.append(f"Working directory: {parent_ctx.working_path}")
    lines.append("Return only the actionable findings/result needed by the parent agent; avoid filler.")
    return "\n".join(lines)


def build_subagent_error_result(
    spec: SubagentSpec,
    *,
    status: str = "error",
    error: str,
    model: str = "",
    duration_ms: int = 0,
    tool_calls: int = 0,
) -> dict[str, Any]:
    return {
        "status": status,
        "role": spec.role,
        "mode": spec.mode,
        "model": model,
        "duration_ms": duration_ms,
        "output": "",
        "output_chars": 0,
        "truncated": False,
        "tool_calls": tool_calls,
        "error": error,
    }
