"""Real-runtime deferred context binding for native Agent nodes and AgentPark ACP turns."""
from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
from typing import Any

from src.runtime_context.agent_environment_context import build_agent_environment_context
from src.runtime_context.agent_runtime_context import get_agent_runtime_context
from src.runtime_context.deferred_context import deferred_context_for
from src.tool.deferred_context_tools import (
    DEFERRED_CONTEXT_TOOLS,
    register_deferred_context_entry,
    unregister_deferred_context_tools,
)


def _effective_registered_tools(agent: object) -> list[str]:
    tools = getattr(agent, "tools", None)
    function_map = getattr(tools, "function_map", None)
    if not isinstance(function_map, dict):
        return []
    return sorted(name for name in function_map if name not in DEFERRED_CONTEXT_TOOLS)


def _authorization_revision(agent: object, *, capability_plan: object = None) -> str:
    ctx = get_agent_runtime_context(agent)
    payload = {
        "working_path": ctx.working_path,
        "remote_enabled": ctx.remote_enabled,
        "remote_worker_id": ctx.remote_worker_id,
        "access_role": ctx.access_role,
        "knowledge_ids": list(ctx.knowledge_ids or ()),
        "execution_workspace": dict(ctx.execution_workspace or {}),
        "registered_tools": _effective_registered_tools(agent),
        "mcp_servers": sorted(getattr(capability_plan, "mcp_server_names", ()) or ()) if capability_plan is not None else [],
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def bind_agent_deferred_context(
    agent: object,
    *,
    ctx: Mapping[str, Any] | None = None,
    capability_plan: object = None,
    enabled_by_config: bool = False,
) -> int:
    """Bind turn-scoped deferred context entries and lazy runtime snapshots on an Agent/ACP run.

    Invalidates stale turn entries, revokes stale session entries whenever workspace or
    authorization changes, and unregisters deferred tools if no keys remain.
    """
    raw_ctx = ctx if isinstance(ctx, Mapping) else {}
    supplied = raw_ctx.get("deferred_context")
    has_supplied = isinstance(supplied, Mapping) and bool(supplied)
    opted_in = bool(enabled_by_config or raw_ctx.get("deferred_context_enabled"))

    revision = _authorization_revision(agent, capability_plan=capability_plan)
    registry = deferred_context_for(agent)
    registry.set_revision_checker(lambda: _authorization_revision(agent, capability_plan=capability_plan))
    registry.replace_turn_entries(None)
    registry.invalidate_session_entries_if_revision_changed(revision)

    if not has_supplied and not opted_in:
        if not registry.has_entries():
            unregister_deferred_context_tools(agent)
        return 0

    registered = 0

    if has_supplied:
        for key, item in supplied.items():
            if isinstance(item, Mapping) and ("value" in item or "loader" in item):
                val = item["loader"] if "loader" in item else item["value"]
                register_deferred_context_entry(
                    agent,
                    str(key),
                    val,
                    description=str(item.get("description") or ""),
                    untrusted_data=bool(item.get("untrusted_data", True)),
                    scope=str(item.get("scope") or "turn"),
                    revision=str(item.get("revision") or ""),
                    auth_revision=revision,
                )
            else:
                register_deferred_context_entry(
                    agent,
                    str(key),
                    item,
                    untrusted_data=True,
                    scope="turn",
                    revision="",
                    auth_revision=revision,
                )
            registered += 1

    if opted_in:
        register_deferred_context_entry(
            agent,
            "workspace_environment_details",
            lambda: build_agent_environment_context(agent),
            description="Current workspace, shell, timezone, and execution device metadata.",
            untrusted_data=False,
            scope="turn",
            revision=revision,
            auth_revision=revision,
        )
        registered += 1
        if capability_plan is not None:
            def _load_capabilities() -> dict[str, Any]:
                # Read post-filter registered tools and live runtime knowledge IDs at read time.
                live_ctx = get_agent_runtime_context(agent)
                return {
                    "tools": _effective_registered_tools(agent),
                    "mcp_servers": list(getattr(capability_plan, "mcp_server_names", ()) or ()),
                    "knowledge_count": len(live_ctx.knowledge_ids or ()),
                }

            register_deferred_context_entry(
                agent,
                "runtime_capabilities",
                _load_capabilities,
                description="Authorized tools, MCP servers, and knowledge library counts for this turn.",
                untrusted_data=False,
                scope="turn",
                revision=revision,
                auth_revision=revision,
            )
            registered += 1

    if not registry.has_entries():
        unregister_deferred_context_tools(agent)
    return registered


__all__ = ["bind_agent_deferred_context"]
