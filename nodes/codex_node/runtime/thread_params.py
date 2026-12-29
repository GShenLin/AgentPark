"""Thread start/resume parameter construction and response contracts for Codex app-server."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CodexThreadStartResult:
    thread_id: str
    thread: dict[str, Any]
    requested_model: str = ""
    effective_model: str = ""
    model_provider: str = ""
    requested_reasoning_effort: str = ""
    effective_reasoning_effort: str | None = None
    requested_service_tier: str = ""
    effective_service_tier: str | None = None
    effective_approval_policy: Any = None
    effective_approvals_reviewer: str = ""
    effective_sandbox: Any = None
    active_permission_profile: Any = None
    cwd: str = ""
    runtime_workspace_roots: tuple[str, ...] = ()
    isolated_dynamic_tools: bool = False
    instruction_sources: tuple[str, ...] = ()


def build_thread_start_params(
    *,
    model: str,
    model_provider: str,
    provider_config: dict[str, Any],
    cwd: str,
    sandbox: str,
    base_instructions: str = "",
    developer_instructions: str = "",
    reasoning_effort: str = "",
    reasoning_summary: str = "",
    web_search: str = "disabled",
    approval_policy: str = "never",
    approvals_reviewer: str = "",
    service_tier: str = "",
    resume_thread_id: str = "",
    mcp_servers: dict[str, Any] | None = None,
    disable_implicit_project_trust: bool = False,
    isolated_dynamic_tools: bool = False,
    dynamic_tools: list[dict[str, Any]] | None = None,
    ephemeral: bool | None = None,
) -> tuple[str, dict[str, Any]]:
    if isolated_dynamic_tools:
        if resume_thread_id:
            raise ValueError("isolated_dynamic_tools cannot be used with thread/resume.")
        if not str(base_instructions or "").strip() or not str(developer_instructions or "").strip():
            raise ValueError("isolated_dynamic_tools requires explicit base_instructions and developer_instructions.")
        if ephemeral is False:
            raise ValueError("isolated_dynamic_tools requires ephemeral=True.")
    config_overrides: dict[str, Any] = {f"model_providers.{model_provider}": provider_config}
    if reasoning_effort:
        config_overrides["model_reasoning_effort"] = reasoning_effort
    if reasoning_summary:
        config_overrides["model_reasoning_summary"] = reasoning_summary
    config_overrides["web_search"] = "disabled" if isolated_dynamic_tools else web_search
    if mcp_servers and not isolated_dynamic_tools:
        for server_name, server_cfg in mcp_servers.items():
            config_overrides[f"mcp_servers.{server_name}"] = server_cfg
    params: dict[str, Any] = {
        "model": model,
        "modelProvider": model_provider,
        "cwd": cwd,
        "approvalPolicy": approval_policy or "never",
        "sandbox": sandbox,
        "config": config_overrides,
    }
    if approvals_reviewer:
        params["approvalsReviewer"] = approvals_reviewer
    if service_tier:
        params["serviceTier"] = service_tier
    if not resume_thread_id:
        params["experimentalRawEvents"] = True
        if disable_implicit_project_trust:
            params["disableImplicitProjectTrust"] = True
        if isolated_dynamic_tools:
            params["disableImplicitProjectTrust"] = True
            params["isolatedDynamicTools"] = True
            params["ephemeral"] = True
            params["environments"] = []
        elif ephemeral is not None:
            params["ephemeral"] = bool(ephemeral)
        if dynamic_tools:
            params["dynamicTools"] = list(dynamic_tools)
    if base_instructions:
        params["baseInstructions"] = base_instructions
    if developer_instructions:
        params["developerInstructions"] = developer_instructions
    if resume_thread_id:
        params["threadId"] = resume_thread_id
        return "thread/resume", params
    return "thread/start", params


def parse_thread_start_result(
    result: dict[str, Any],
    *,
    model: str,
    model_provider: str,
    reasoning_effort: str,
    service_tier: str,
    resume_thread_id: str = "",
    isolated_dynamic_tools: bool = False,
    error_type: type[Exception],
) -> CodexThreadStartResult:
    thread = result.get("thread")
    thread_id = str(thread.get("id") or "").strip() if isinstance(thread, dict) else ""
    if not thread_id:
        raise error_type("Codex app-server did not return a thread id.")
    if resume_thread_id and thread_id != resume_thread_id:
        raise error_type(
            f"Codex app-server thread/resume returned thread {thread_id!r}, expected {resume_thread_id!r}."
        )
    applied_isolated = result.get("isolatedDynamicTools") is True
    if isolated_dynamic_tools and not applied_isolated:
        raise error_type("Codex app-server did not confirm isolatedDynamicTools policy on thread/start.")
    sources = result.get("instructionSources")
    instruction_sources = tuple(
        str(item) for item in sources if isinstance(item, str) and item
    ) if isinstance(sources, list) else ()
    raw_roots = result.get("runtimeWorkspaceRoots")
    workspace_roots = tuple(
        str(item) for item in raw_roots if isinstance(item, str) and item
    ) if isinstance(raw_roots, list) else ()
    raw_effort = result.get("reasoningEffort")
    raw_tier = result.get("serviceTier")
    return CodexThreadStartResult(
        thread_id=thread_id,
        thread=dict(thread) if isinstance(thread, dict) else {},
        requested_model=model,
        effective_model=str(result.get("model") or ""),
        model_provider=str(result.get("modelProvider") or model_provider),
        requested_reasoning_effort=reasoning_effort,
        effective_reasoning_effort=str(raw_effort) if isinstance(raw_effort, str) else None,
        requested_service_tier=service_tier,
        effective_service_tier=str(raw_tier) if isinstance(raw_tier, str) else None,
        effective_approval_policy=result.get("approvalPolicy"),
        effective_approvals_reviewer=str(result.get("approvalsReviewer") or ""),
        effective_sandbox=result.get("sandbox"),
        active_permission_profile=result.get("activePermissionProfile"),
        cwd=str(result.get("cwd") or ""),
        runtime_workspace_roots=workspace_roots,
        isolated_dynamic_tools=applied_isolated,
        instruction_sources=instruction_sources,
    )


def list_threads_paginated(request_fn, *, error_type: type[Exception]) -> list[dict[str, Any]]:
    threads: list[dict[str, Any]] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    while True:
        params: dict[str, Any] = {
            "limit": 100,
            "sortKey": "updated_at",
            "sortDirection": "desc",
            "modelProviders": [],
        }
        if cursor:
            params["cursor"] = cursor
        result = request_fn("thread/list", params, timeout=30.0)
        data = result.get("data")
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise error_type("Codex app-server thread/list returned invalid thread data.")
        threads.extend(dict(item) for item in data)
        next_cursor = str(result.get("nextCursor") or "").strip()
        if not next_cursor:
            return threads
        if next_cursor in seen_cursors:
            raise error_type("Codex app-server thread/list returned a repeated pagination cursor.")
        seen_cursors.add(next_cursor)
        cursor = next_cursor


def read_thread_snapshot(request_fn, thread_id: str, *, error_type: type[Exception]) -> dict[str, Any]:
    selected_thread_id = str(thread_id or "").strip()
    if not selected_thread_id:
        raise ValueError("Codex thread id is required.")
    result = request_fn("thread/read", {"threadId": selected_thread_id, "includeTurns": True}, timeout=30.0)
    thread = result.get("thread")
    if not isinstance(thread, dict):
        raise error_type("Codex app-server thread/read returned no thread.")
    returned_thread_id = str(thread.get("id") or "").strip()
    if returned_thread_id != selected_thread_id:
        raise error_type(
            f"Codex app-server thread/read returned thread {returned_thread_id!r}, expected {selected_thread_id!r}."
        )
    return dict(thread)


__all__ = [
    "CodexThreadStartResult",
    "build_thread_start_params",
    "list_threads_paginated",
    "parse_thread_start_result",
    "read_thread_snapshot",
]
