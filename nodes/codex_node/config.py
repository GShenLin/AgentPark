from __future__ import annotations

"""Configuration parsing for the Codex node."""

from dataclasses import dataclass
import os
from typing import Any

from src.node_storage.node_config_service import read_node_config_optional
from src.workspace_settings import get_workspace_root


CODEX_REASONING_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent")
CODEX_WEB_SEARCH_MODES = ("disabled", "cached", "indexed", "live")
CODEX_APPROVAL_POLICIES = ("never", "on-request", "untrusted")
CODEX_APPROVALS_REVIEWERS = ("", "user", "auto_review", "guardian_subagent")
CODEX_SERVICE_TIERS = ("", "fast", "flex", "priority")
CODEX_REASONING_SUMMARIES = ("", "auto", "concise", "detailed", "none")


@dataclass(frozen=True)
class CodexNodeRunRequest:
    graph_id: str
    node_id: str
    provider_id: str
    model_id: str
    instruction: str
    command: str
    cwd: str
    sandbox: str
    reasoning_effort: str
    web_search: str
    approval_policy: str = "never"
    approvals_reviewer: str = ""
    service_tier: str = ""
    reasoning_summary: str = ""
    base_instructions: str = ""
    isolated_dynamic_tools: bool = False


def load_codex_node_run_request(context: dict[str, Any] | None, *, config_path: str) -> CodexNodeRunRequest:
    ctx = dict(context or {})
    config = _read_config(config_path)

    def setting(name: str, default: object = None) -> object:
        return config.get(name, default) if config is not None and name in config else ctx.get(name, default)

    provider_id = str(setting("provider_id") or "").strip()
    if not provider_id:
        raise ValueError("provider_id is required")
    command = str(setting("codex_command", "codex") or "").strip()
    if not command:
        raise ValueError("codex_command is required")
    sandbox = str(setting("sandbox", "danger-full-access") or "").strip()
    if sandbox not in {"read-only", "workspace-write", "danger-full-access"}:
        raise ValueError(f"Unsupported Codex sandbox: {sandbox or '<empty>'}")
    reasoning_effort = str(setting("reasoning_effort", "high") or "").strip()
    if reasoning_effort not in CODEX_REASONING_EFFORTS:
        raise ValueError(
            f"Unsupported Codex reasoning_effort: {reasoning_effort or '<empty>'} "
            f"(supported: {', '.join(CODEX_REASONING_EFFORTS)})"
        )
    web_search = str(setting("web_search", "disabled") or "").strip()
    if web_search not in CODEX_WEB_SEARCH_MODES:
        raise ValueError(
            f"Unsupported Codex web_search mode: {web_search or '<empty>'} "
            f"(supported: {', '.join(CODEX_WEB_SEARCH_MODES)})"
        )
    approval_policy = str(setting("approval_policy", "never") or "never").strip()
    if approval_policy not in CODEX_APPROVAL_POLICIES:
        raise ValueError(
            f"Unsupported Codex approval_policy: {approval_policy or '<empty>'} "
            f"(supported: {', '.join(CODEX_APPROVAL_POLICIES)})"
        )
    approvals_reviewer = str(setting("approvals_reviewer", "") or "").strip()
    if approvals_reviewer not in CODEX_APPROVALS_REVIEWERS:
        raise ValueError(
            f"Unsupported Codex approvals_reviewer: {approvals_reviewer!r} "
            f"(supported: user, auto_review, guardian_subagent)"
        )
    service_tier = str(setting("service_tier", "") or "").strip()
    if service_tier not in CODEX_SERVICE_TIERS:
        raise ValueError(
            f"Unsupported Codex service_tier: {service_tier!r} "
            f"(supported: fast, flex, priority)"
        )
    reasoning_summary = str(setting("reasoning_summary", "") or "").strip()
    if reasoning_summary not in CODEX_REASONING_SUMMARIES:
        raise ValueError(
            f"Unsupported Codex reasoning_summary: {reasoning_summary!r} "
            f"(supported: auto, concise, detailed, none)"
        )
    instruction = str(setting("instruction") or "").strip()
    base_instructions = str(setting("base_instructions", "") or "").strip()
    raw_isolated = setting("isolated_dynamic_tools", False)
    if not isinstance(raw_isolated, bool):
        raise ValueError("Codex isolated_dynamic_tools must be a boolean.")
    if raw_isolated and (not base_instructions or not instruction):
        raise ValueError(
            "Codex isolated_dynamic_tools requires explicit base_instructions and instruction."
        )

    workspace_root = os.path.abspath(get_workspace_root())
    raw_cwd = str(setting("working_path") or "").strip()
    cwd = os.path.abspath(os.path.expanduser(raw_cwd)) if raw_cwd else workspace_root
    if not os.path.isdir(cwd):
        raise ValueError(f"Codex working_path does not exist: {cwd}")

    return CodexNodeRunRequest(
        graph_id=str(ctx.get("graph_id") or "default").strip() or "default",
        node_id=str(ctx.get("node_instance_id") or ctx.get("node_id") or "codex").strip() or "codex",
        provider_id=provider_id,
        model_id=str(setting("model", "") or "").strip(),
        instruction=instruction,
        command=command,
        cwd=cwd,
        sandbox=sandbox,
        reasoning_effort=reasoning_effort,
        web_search=web_search,
        approval_policy=approval_policy,
        approvals_reviewer=approvals_reviewer,
        service_tier=service_tier,
        reasoning_summary=reasoning_summary,
        base_instructions=base_instructions,
        isolated_dynamic_tools=raw_isolated,
    )


def _read_config(path: str) -> dict[str, Any] | None:
    if not path or not os.path.isfile(path):
        return None
    value = read_node_config_optional(path)
    if not isinstance(value, dict):
        raise ValueError("Codex node config must be a JSON object.")
    return value


__all__ = [
    "CODEX_APPROVAL_POLICIES",
    "CODEX_APPROVALS_REVIEWERS",
    "CODEX_REASONING_EFFORTS",
    "CODEX_REASONING_SUMMARIES",
    "CODEX_SERVICE_TIERS",
    "CODEX_WEB_SEARCH_MODES",
    "CodexNodeRunRequest",
    "load_codex_node_run_request",
]
