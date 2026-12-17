"""Resident native stream-json process with an independently persisted conversation."""
from __future__ import annotations

import json

from src.agent_groups.agent_tools import build_member_group_context_prompt
from src.harness.jsonl_process import JsonlProcess
from src.harness.antigravity_environment import configure_native_environment
from src.mcp.harness_bridge import sync_workspace_mcp_config
from .resident import ResidentCliAdapter
from .antigravity_config import execution_options, RUNTIME_MODEL
from .antigravity_events import AntigravityEvents
from .cli_session import string_field, write_json

class Adapter(ResidentCliAdapter):
    harness_id = "antigravity"

    def options(self, context):
        return execution_options(context)

    def open(self, request, argv, env, options, events):
        if request.auth_mode == "provider":
            if self.lease is None:
                raise RuntimeError("Antigravity provider mode requires an active gateway lease.")
            env.update(
                AGY_LLM_GATEWAY_URL=self.lease.base_url,
                AGY_LLM_GATEWAY_API_KEY=self.lease.token,
                AGY_LLM_GATEWAY_WIRE_PROTOCOL="openai",
                AGY_LLM_GATEWAY_MODELS=RUNTIME_MODEL,
                AGY_CLI_DISABLE_AUTO_UPDATE="1",
            )
            selected_model = RUNTIME_MODEL
        else:
            configure_native_environment(env)
            selected_model = request.native_model or None

        sync_workspace_mcp_config(
            request.cwd,
            enabled=request.connect_agentpark_mcp,
            graph_id=request.graph_id,
            node_id=request.node_instance_id,
            session_id=request.session_id,
        )

        path = request.state_dir / "session.json"
        conversation = ""
        if path.exists():
            state = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(state, dict) or state.get("cwd") != request.cwd:
                raise ValueError("Antigravity working directory changed. Restore it or clear this node's memory first.")
            conversation = string_field(state, "conversation_id")
        self.parser = AntigravityEvents(
            events,
            model=selected_model,
            conversation=conversation,
            on_init=lambda value: write_json(path, {"conversation_id": value, "cwd": request.cwd}),
        )
        argv = [*argv, "--input-format", "stream-json", "--output-format", "stream-json", "--disable-slash-commands"]
        if selected_model:
            argv += ["--model", selected_model]
        if conversation:
            argv += ["--conversation", conversation]
        if options.mode:
            argv += ["--mode", options.mode]
        if options.auto_approve:
            argv.append("--dangerously-skip-permissions")
        self.client = JsonlProcess(argv, cwd=request.cwd, env=env,
            cancel_source=request.cancel_source)
        self.parser.handle(json.dumps(self.client.receive(), ensure_ascii=False))
        if not self.parser.initialized:
            raise RuntimeError("Antigravity did not initialize its conversation.")

    def turn(self, text, request, events):
        parser = AntigravityEvents(
            events,
            model=self.parser.model,
            conversation=self.parser.conversation,
            on_init=self.parser.on_init,
        )
        parser.initialized = True
        group_directive = build_member_group_context_prompt(
            getattr(request, "group_graph_dir", ""),
            getattr(request, "group_id", ""),
            getattr(request, "node_instance_id", ""),
            session_id=getattr(request, "session_id", "default"),
            active_dispatch_id=getattr(request, "active_group_dispatch_id", ""),
            access_role=getattr(request, "access_role", "developer"),
        )
        prefix = "\n\n".join(filter(None, (group_directive, request.instruction)))
        prompt = f"{prefix}\n\n{text}" if prefix else text
        self.client.send({"event": "user", "message": {"content": prompt}})
        try:
            while parser.result is None:
                parser.handle(json.dumps(self.client.receive(), ensure_ascii=False))
            return parser.finish()
        except Exception as exc:
            parser.abort(exc)
            raise
