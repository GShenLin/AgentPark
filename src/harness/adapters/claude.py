from __future__ import annotations

import json
import os
from pathlib import Path

from nodes.agent_provider_runtime import stream_callback
from src.agent_groups.agent_tools import build_member_group_context_prompt, resolve_member_group
from src.mcp.harness_bridge import AGENTPARK_MCP_SERVER_NAME, build_stdio_agentpark_mcp_dict
from src.runtime_cancellation import raise_if_cancel_requested
from src.tool.tool_stats_store import ToolCallStatsRecorder

from nodes.claude_node.config import load_claude_node_run_request
from nodes.claude_node.runtime.contracts import ClaudeSessionSpec
from nodes.claude_node.runtime.session_state import SESSION_STATE_FILENAME
from nodes.claude_node.runtime.session_state import session_runtime_key
from src.harness.claude_sdk import ensure_sdk_on_path

from src.harness.contracts import HarnessContext, HarnessResult
from src.harness.provider_binding import ProviderBinding
from src.harness.install_manager import resolve_command
from src.harness.assistant_messages import persisting_event_handler

ClaudeLiveBridge = None
ClaudeSessionManager = None
if ensure_sdk_on_path():
    try:
        from nodes.claude_node.runtime.live_bridge import ClaudeLiveBridge
        from nodes.claude_node.runtime.session_manager import ClaudeSessionManager
    except ModuleNotFoundError:
        ClaudeLiveBridge = None
        ClaudeSessionManager = None


def _require_runtime():
    global ClaudeLiveBridge, ClaudeSessionManager
    if ClaudeLiveBridge is not None and ClaudeSessionManager is not None:
        return ClaudeLiveBridge, ClaudeSessionManager
    if not ensure_sdk_on_path():
        raise RuntimeError("Claude Agent SDK is not installed. Install Claude Code in Settings -> Harness.")
    from nodes.claude_node.runtime.live_bridge import ClaudeLiveBridge as bridge_cls
    from nodes.claude_node.runtime.session_manager import ClaudeSessionManager as manager_cls
    ClaudeLiveBridge = bridge_cls
    ClaudeSessionManager = manager_cls
    return ClaudeLiveBridge, ClaudeSessionManager


class Adapter:
    def __init__(self):
        self.session_key = ""
        self.manager = None

    def prepare(self, context):
        _, session_manager_cls = _require_runtime()
        request, spec = self._spec(context)
        self.session_key = spec.session_key
        self.manager = session_manager_cls.instance()
        self.manager.prepare(spec)
        return request

    def is_alive(self):
        return bool(self.session_key) and self.manager is not None and self.manager.is_alive(self.session_key)

    def close(self):
        if self.session_key and self.manager is not None:
            self.manager.close_session(self.session_key)
            self.session_key = ""

    def _spec(self, context):
        ctx = context.values
        config_path = context.config_path
        node_directory = context.node_directory
        request = load_claude_node_run_request(ctx, config_path=config_path)
        access_role = str(ctx.get("access_role") or "").strip().lower()
        permission_mode = "plan" if access_role == "nondeveloper" else request.permission_mode
        binding = ProviderBinding.resolve(request.provider_id, request.model_id)
        model = binding.model_id

        state_path = os.path.join(node_directory, SESSION_STATE_FILENAME)
        session_key = session_runtime_key(request.graph_id, request.node_id, state_path)
        session_id = str(ctx.get("session_id") or "default").strip() or "default"
        active_dispatch_id = str(ctx.get("active_group_dispatch_id") or "").strip()
        instruction = request.instruction
        mcp_servers: tuple[tuple[str, str], ...] = ()
        if not ctx.get("group_chat_id") and config_path:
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
                instruction = "\n\n".join(filter(None, (group_directive, instruction)))
                server_cfg = build_stdio_agentpark_mcp_dict(
                    request.graph_id, request.node_id, session_id=session_id,
                )
                mcp_servers = ((AGENTPARK_MCP_SERVER_NAME, json.dumps(server_cfg, ensure_ascii=False, sort_keys=True)),)
        return request, ClaudeSessionSpec(
            session_key=session_key,
            provider_id=request.provider_id,
            model=model,
            command=resolve_command("claude", request.command),
            cwd=request.cwd,
            permission_mode=permission_mode,
            state_path=state_path,
            instruction=instruction,
            reasoning_effort=request.reasoning_effort,
            inherit_mcp_servers=request.inherit_mcp_servers,
            mcp_servers=mcp_servers,
        )

    def run(self, text: str, context: HarnessContext) -> HarnessResult:
        bridge_cls, session_manager_cls = _require_runtime()
        ctx = context.values
        request, spec = self._spec(context)
        self.session_key = spec.session_key
        cancel_source = ctx.get("cancel_event") or ctx.get("cancel_check")
        raise_if_cancel_requested(cancel_source)
        tool_stats = ToolCallStatsRecorder(
            provider_id=request.provider_id,
            graph_id=request.graph_id,
            node_id=request.node_id,
        )
        bridge = bridge_cls(
            persisting_event_handler(context, stream_callback(ctx)),
            tool_event_callback=tool_stats.handle,
            provider_id=request.provider_id,
        )
        self.manager = session_manager_cls.instance()
        final_text = self.manager.run_turn(
            spec,
            text,
            event_handler=bridge.handle,
            gateway_observer=bridge.observe_gateway_request,
            cancel_source=cancel_source,
            consume_user_inputs=ctx.get("consume_user_inputs"),
        )
        raise_if_cancel_requested(cancel_source)
        structured_result = bridge.emit_done(final_text)

        return HarnessResult(final_text, structured_result)
