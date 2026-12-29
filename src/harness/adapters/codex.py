from __future__ import annotations

import json
import os
from pathlib import Path

from nodes.agent_provider_runtime import stream_callback
from src.agent_groups.agent_tools import build_member_group_context_prompt, resolve_member_group
from src.mcp.harness_bridge import AGENTPARK_MCP_SERVER_NAME, build_stdio_agentpark_mcp_dict
from src.runtime_cancellation import raise_if_cancel_requested
from src.tool.tool_stats_store import ToolCallStatsRecorder

from nodes.codex_node.config import load_codex_node_run_request
from nodes.codex_node.runtime.dynamic_tools import CodexDynamicTool, DynamicToolRegistry
from nodes.codex_node.runtime.interaction_handlers import (
    build_interactive_elicitation_handler,
    build_interactive_permissions_handler,
    build_interactive_user_input_handler,
    function_to_dynamic_tool,
)
from nodes.codex_node.runtime.live_bridge import CodexLiveBridge
from nodes.codex_node.runtime.server_requests import CodexServerRequestHandlers, build_interactive_approval_handler
from nodes.codex_node.runtime.session_manager import CodexSessionManager, CodexSessionSpec
from nodes.codex_node.runtime.thread_state import THREAD_STATE_FILENAME, session_runtime_key
from nodes.codex_node.runtime.turn_controls import inject_runtime_event_context

from src.harness.assistant_messages import persisting_event_handler
from src.harness.contracts import HarnessContext, HarnessResult
from src.harness.install_manager import resolve_command
from src.harness.provider_binding import ProviderBinding


def _normalize_dynamic_tools(raw_tools: object) -> list[CodexDynamicTool] | None:
    if raw_tools is None:
        return None
    if not isinstance(raw_tools, (list, tuple)):
        raise TypeError("Codex dynamic_tools must be a list or tuple of CodexDynamicTool or callables.")
    normalized: list[CodexDynamicTool] = []
    for item in raw_tools:
        if isinstance(item, CodexDynamicTool):
            normalized.append(item)
        elif callable(item):
            normalized.append(function_to_dynamic_tool(item))
        else:
            raise TypeError(f"Unsupported Codex dynamic tool entry: {type(item).__name__}")
    return normalized


class Adapter:
    def __init__(self):
        self.session_key = ""
        self.manager = None

    def prepare(self, context):
        request, spec, dynamic_tools = self._spec_with_tools(context)
        self.session_key = spec.session_key
        self.manager = CodexSessionManager.instance()
        initial_registry = DynamicToolRegistry(dynamic_tools) if dynamic_tools is not None else None
        if initial_registry is not None:
            self.manager.prepare(spec, initial_dynamic_tools=initial_registry)
        else:
            self.manager.prepare(spec)
        return request

    def is_alive(self):
        return bool(self.session_key) and self.manager is not None and self.manager.is_alive(self.session_key)

    def close(self):
        if self.session_key and self.manager is not None:
            self.manager.close_session(self.session_key)
            self.session_key = ""

    def _spec(self, context):
        request, spec, _ = self._spec_with_tools(context)
        return request, spec

    def _spec_with_tools(self, context):
        ctx = context.values
        config_path = context.config_path
        node_directory = context.node_directory
        request = load_codex_node_run_request(ctx, config_path=config_path)
        dynamic_tools = _normalize_dynamic_tools(ctx.get("dynamic_tools"))
        dynamic_tools_sig = ""
        if dynamic_tools:
            defs = DynamicToolRegistry(dynamic_tools).definitions
            dynamic_tools_sig = json.dumps(defs, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        access_role = str(ctx.get("access_role") or "").strip().lower()
        sandbox = "read-only" if access_role == "nondeveloper" else request.sandbox
        binding = ProviderBinding.resolve(request.provider_id, request.model_id)
        model = binding.model_id
        if request.web_search != "disabled" and binding.protocol != "responses":
            raise ValueError("Codex hosted web_search requires a Provider with responsesApi=true.")

        state_path = os.path.join(node_directory, THREAD_STATE_FILENAME)
        session_key = session_runtime_key(request.graph_id, request.node_id, state_path)
        session_id = str(ctx.get("session_id") or "default").strip() or "default"
        active_dispatch_id = str(ctx.get("active_group_dispatch_id") or "").strip()
        developer_instructions = request.instruction
        base_instructions = request.base_instructions
        isolated = request.isolated_dynamic_tools
        mcp_servers: tuple[tuple[str, str], ...] = ()
        if isolated:
            if not base_instructions or not developer_instructions:
                raise ValueError(
                    "Codex isolated_dynamic_tools requires explicit base_instructions and developer_instructions."
                )
        elif not ctx.get("group_chat_id") and config_path:
            node_root = Path(config_path).resolve().parent
            resolved_group = resolve_member_group(node_root, request.node_id)
            if resolved_group is not None:
                group_directive = build_member_group_context_prompt(
                    node_root.parent,
                    resolved_group[1].id,
                    request.node_id,
                    session_id=session_id,
                    active_dispatch_id=active_dispatch_id,
                )
                developer_instructions = "\n\n".join(filter(None, (group_directive, developer_instructions)))
                server_cfg = build_stdio_agentpark_mcp_dict(
                    request.graph_id, request.node_id, session_id=session_id,
                )
                mcp_servers = ((AGENTPARK_MCP_SERVER_NAME, json.dumps(server_cfg, ensure_ascii=False, sort_keys=True)),)
        return request, CodexSessionSpec(
            session_key=session_key,
            provider_id=request.provider_id,
            model=model,
            command=resolve_command("codex", request.command),
            cwd=request.cwd,
            sandbox=sandbox,
            state_path=state_path,
            developer_instructions=developer_instructions,
            base_instructions=base_instructions,
            reasoning_effort=request.reasoning_effort,
            reasoning_summary=request.reasoning_summary,
            web_search=request.web_search,
            approval_policy=request.approval_policy,
            approvals_reviewer=request.approvals_reviewer,
            service_tier=request.service_tier,
            mcp_servers=mcp_servers,
            isolated_dynamic_tools=isolated,
            ephemeral=True if isolated else None,
            dynamic_tools_signature=dynamic_tools_sig,
        ), dynamic_tools

    def run(self, text: str, context: HarnessContext) -> HarnessResult:
        ctx = context.values
        request, spec, dynamic_tools = self._spec_with_tools(context)
        self.session_key = spec.session_key
        cancel_source = ctx.get("cancel_event") or ctx.get("cancel_check")
        raise_if_cancel_requested(cancel_source)
        tool_stats = ToolCallStatsRecorder(
            provider_id=request.provider_id,
            graph_id=request.graph_id,
            node_id=request.node_id,
        )
        bridge = CodexLiveBridge(
            persisting_event_handler(context, stream_callback(ctx)),
            tool_event_callback=tool_stats.handle,
            provider_id=request.provider_id,
        )
        self.manager = CodexSessionManager.instance()
        run_kwargs: dict[str, object] = {
            "event_handler": bridge.handle,
            "cancel_source": cancel_source,
            "consume_user_inputs": ctx.get("consume_user_inputs"),
        }
        trace_id = str(ctx.get("task_id") or "").strip()
        if trace_id:
            run_kwargs["trace_id"] = trace_id
        if ctx.get("restart_recovery") is not None:
            run_kwargs["restart_recovery"] = ctx.get("restart_recovery")

        interactive_approval = spec.approval_policy != "never"
        run_kwargs["server_request_handlers"] = CodexServerRequestHandlers(
            on_approval=(
                build_interactive_approval_handler(
                    graph_id=request.graph_id,
                    node_id=request.node_id,
                    cwd=request.cwd,
                    emit_notice=bridge._emit,
                    is_alive=self.is_alive,
                    cancel_source=cancel_source,
                )
                if interactive_approval
                else None
            ),
            on_permissions=(
                build_interactive_permissions_handler(
                    graph_id=request.graph_id,
                    node_id=request.node_id,
                    cwd=request.cwd,
                    emit_notice=bridge._emit,
                    is_alive=self.is_alive,
                    cancel_source=cancel_source,
                )
                if interactive_approval
                else None
            ),
            on_elicitation=build_interactive_elicitation_handler(
                graph_id=request.graph_id,
                node_id=request.node_id,
                emit_notice=bridge._emit,
                is_alive=self.is_alive,
                cancel_source=cancel_source,
            ),
            on_user_input=build_interactive_user_input_handler(
                graph_id=request.graph_id,
                node_id=request.node_id,
                cwd=request.cwd,
                emit_notice=bridge._emit,
                is_alive=self.is_alive,
                cancel_source=cancel_source,
            ),
        )
        if dynamic_tools is not None:
            run_kwargs["dynamic_tools"] = dynamic_tools

        effective_text = (
            text
            if spec.isolated_dynamic_tools
            else inject_runtime_event_context(text, ctx.get("runtime_event_context_fragments"))
        )
        final_text = self.manager.run_turn(spec, effective_text, **run_kwargs)
        raise_if_cancel_requested(cancel_source)
        structured_result = bridge.emit_done(final_text)

        return HarnessResult(final_text, structured_result)
