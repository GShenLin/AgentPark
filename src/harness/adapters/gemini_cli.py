"""Own an official @google/gemini-cli ACP child with native OAuth or Provider auth."""
from __future__ import annotations

from dataclasses import replace
import json

from src.agent_groups.agent_tools import build_member_group_context_prompt
from src.harness.acp_client import AcpClient
from src.harness.acp_controls import initialize
from src.harness.acp_events import AcpEvents
from src.harness.acp_protocol import ACP_PROTOCOL_V1, supports_session_load, supports_session_resume
from src.mcp.harness_bridge import build_acp_agentpark_mcp_server
from .cli_session import string_field, write_json
from .gemini_cli_config import build_gemini_cli_env, gemini_cli_options
from .resident_acp import ResidentAcpAdapter


class Adapter(ResidentAcpAdapter):
    harness_id = "gemini_cli"
    uses_provider_gateway = False

    def options(self, context):
        return gemini_cli_options(context)

    def open(self, request, argv, env, options, events):
        parser = AcpEvents(events)
        state_path = request.state_dir / "session.json"
        saved_session_id = ""
        if state_path.exists():
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if not isinstance(state, dict) or state.get("cwd") != request.cwd:
                raise ValueError(
                    "Gemini CLI working directory changed. Restore it or clear this node's memory before switching."
                )
            saved_session_id = string_field(state, "session_id")
            parser.bind(saved_session_id)

        child_env = build_gemini_cli_env(env, request)
        selected_model = request.native_model if request.auth_mode == "native" else (
            request.binding.model_id if request.binding is not None else ""
        )
        cmd = [*argv, "--acp", "--approval-mode", options.approval_mode]
        if selected_model:
            cmd += ["--model", selected_model]

        self.client = client = AcpClient(
            cmd,
            cwd=request.cwd,
            env=child_env,
            cancel_source=request.cancel_source,
            on_update=parser.handle,
        )
        initialized = initialize(client)
        self.protocol_version = int(initialized.get("protocolVersion") or ACP_PROTOCOL_V1)
        client.protocol_version = self.protocol_version
        parser.protocol_version = self.protocol_version

        agent_caps = initialized.get("agentCapabilities")
        can_resume = supports_session_resume(self.protocol_version, agent_caps)
        can_load = supports_session_load(self.protocol_version, agent_caps)

        mcp_servers = (
            [
                build_acp_agentpark_mcp_server(
                    request.graph_id,
                    request.node_instance_id,
                    session_id=request.session_id,
                    protocol_version=self.protocol_version,
                )
            ]
            if request.connect_agentpark_mcp
            else []
        )
        params = {"cwd": request.cwd, "mcpServers": mcp_servers}

        try:
            if saved_session_id and can_resume:
                client.request("session/resume", {**params, "sessionId": saved_session_id})
            elif saved_session_id and can_load:
                client.request("session/load", {**params, "sessionId": saved_session_id})
            else:
                if saved_session_id:
                    parser = AcpEvents(events, protocol_version=self.protocol_version)
                    client.on_update = parser.handle
                created = client.request("session/new", params)
                parser.bind(string_field(created, "sessionId"))
                write_json(state_path, {"session_id": parser.session_id, "cwd": request.cwd})
        except RuntimeError as exc:
            message = str(exc).lower()
            if request.auth_mode == "native" and any(k in message for k in ("auth", "login", "credential", "oauth")):
                raise RuntimeError(
                    "Gemini CLI is not signed in. Run `gemini` in a terminal once to sign in with your "
                    f"Google account, then retry. ({exc})"
                ) from exc
            raise

        self.session_id = parser.session_id

    def turn(self, text, request, events):
        group_directive = build_member_group_context_prompt(
            getattr(request, "group_graph_dir", ""),
            getattr(request, "group_id", ""),
            getattr(request, "node_instance_id", ""),
            session_id=getattr(request, "session_id", "default"),
            active_dispatch_id=getattr(request, "active_group_dispatch_id", ""),
            access_role=getattr(request, "access_role", "developer"),
        )
        effective_request = request
        if group_directive:
            combined = "\n\n".join(filter(None, (group_directive, request.instruction)))
            effective_request = replace(request, instruction=combined)
        return super().turn(text, effective_request, events)
