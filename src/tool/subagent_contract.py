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
    role_name: str = ""
    instructions: str = ""
    provider_id: str = ""
    reasoning_effort: str = ""
    allowed_tool_modules: tuple[str, ...] | None = None
    allowed_skills: tuple[str, ...] = ()


def parse_subagent_spec(
    *,
    role: object = "",
    task: object,
    mode: object = None,
    context: object = "",
    model: object = "",
    timeout_sec: object = None,
    role_name: object = "",
    role_registry: Any = None,
) -> SubagentSpec:
    if role_name is None:
        cleaned_role_name = ""
    elif isinstance(role_name, str):
        cleaned_role_name = role_name.strip()
    else:
        raise ValueError("role_name must be a string.")

    role_def = None
    if cleaned_role_name:
        if role_registry is None:
            from src.tool.subagent_roles import SubagentRoleRegistry
            role_registry = SubagentRoleRegistry()
        role_def = role_registry.require(cleaned_role_name)

    if role is None or (isinstance(role, str) and not role.strip()):
        if role_def is not None:
            cleaned_role = role_def.name
        else:
            raise ValueError("role must be a non-empty string.")
    elif isinstance(role, str):
        cleaned_role = role.strip()
    else:
        raise ValueError("role must be a non-empty string.")

    if len(cleaned_role) > 120:
        raise ValueError("role must be at most 120 characters.")
    if not isinstance(task, str) or not task.strip():
        raise ValueError("task must be a non-empty string.")

    if mode is None or (isinstance(mode, str) and not mode.strip()):
        resolved_mode = role_def.mode if role_def is not None else "research"
    elif isinstance(mode, str) and mode.strip().lower() in SUBAGENT_MODES:
        resolved_mode = mode.strip().lower()
        if role_def is not None and resolved_mode != role_def.mode:
            raise ValueError(
                f"mode {resolved_mode!r} conflicts with named role {role_def.name!r} (mode={role_def.mode!r})."
            )
    else:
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
    if not cleaned_model and role_def is not None and role_def.model_id:
        cleaned_model = role_def.model_id

    raw_timeout = (role_def.timeout_sec if role_def is not None else DEFAULT_TIMEOUT_SEC) if timeout_sec is None else timeout_sec
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
        raise ValueError(f"timeout_sec must be a number between 5 and {MAX_TIMEOUT_SEC}.")
    resolved_timeout = int(raw_timeout)
    if not 5 <= resolved_timeout <= MAX_TIMEOUT_SEC:
        raise ValueError(f"timeout_sec must be between 5 and {MAX_TIMEOUT_SEC}.")

    return SubagentSpec(
        role=cleaned_role,
        task=task.strip(),
        mode=resolved_mode,
        context=cleaned_context,
        model=cleaned_model,
        timeout_sec=resolved_timeout,
        role_name=role_def.name if role_def is not None else "",
        instructions=role_def.instructions if role_def is not None else "",
        provider_id=role_def.provider_id if role_def is not None else "",
        reasoning_effort=role_def.reasoning_effort if role_def is not None else "",
        allowed_tool_modules=role_def.allowed_tool_modules if role_def is not None else None,
        allowed_skills=role_def.allowed_skills if role_def is not None else (),
    )


def build_subagent_system_prompt(spec: SubagentSpec, parent_ctx: AgentRuntimeContext) -> str:
    role_label = f"{spec.role} (role: {spec.role_name})" if spec.role_name and spec.role_name != spec.role else spec.role
    lines = [
        f"You are an ephemeral in-node subagent acting as: {role_label}.",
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
    if spec.instructions:
        lines.append(f"Role instructions:\n{spec.instructions}")
    if spec.allowed_skills:
        lines.append(f"Allowed skills: {', '.join(spec.allowed_skills)}")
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
    subagent_id: str = "",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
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
    if subagent_id:
        payload["subagent_id"] = subagent_id
    if spec.role_name:
        payload["role_name"] = spec.role_name
    return payload
