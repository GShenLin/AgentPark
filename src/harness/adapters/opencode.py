"""Own an official OpenCode ACP child and resume node-scoped native sessions."""
from __future__ import annotations

import json

from src.harness.acp_client import AcpClient
from src.harness.acp_controls import initialize
from src.harness.acp_events import AcpEvents
from src.harness.acp_protocol import (
    ACP_PROTOCOL_V1,
    build_set_config_option_params,
    supports_session_close,
    supports_session_resume,
)
from .cli_session import string_field, write_json
from .opencode_config import agent_mode, runtime_config, RUNTIME_MODEL, select_option
from .resident_acp import ResidentAcpAdapter


class Adapter(ResidentAcpAdapter):
    harness_id = "opencode"

    def options(self, context):
        return agent_mode(context)

    def open(self, request, argv, env, options, events):
        parser = AcpEvents(events)
        state_path = request.state_dir / "session.json"
        if state_path.exists():
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if not isinstance(state, dict) or state.get("cwd") != request.cwd:
                raise ValueError("OpenCode session working directory changed. Restore it or clear this node's memory before starting in a different directory.")
            parser.bind(string_field(state, "session_id"))
        env.update(OPENCODE_DB=str(request.state_dir / "sessions.db"),
                   OPENCODE_CONFIG_CONTENT=json.dumps(runtime_config(self.lease.base_url)))
        self.client = client = AcpClient([*argv, "acp"], cwd=request.cwd, env=env,
            cancel_source=request.cancel_source, on_update=parser.handle)
        initialized = initialize(client)
        self.protocol_version = int(initialized.get("protocolVersion") or ACP_PROTOCOL_V1)
        client.protocol_version = self.protocol_version
        parser.protocol_version = self.protocol_version
        agent = initialized.get("agentCapabilities")
        if not supports_session_resume(self.protocol_version, agent) or not supports_session_close(self.protocol_version, agent):
            raise ValueError("OpenCode requires ACP with session resume and close. Update it in Settings → Harness.")
        params = {"cwd": request.cwd, "mcpServers": []}
        if parser.session_id:
            control = client.request("session/resume", {**params, "sessionId": parser.session_id})
        else:
            control = client.request("session/new", params)
            parser.bind(string_field(control, "sessionId"))
            write_json(state_path, {"session_id": parser.session_id, "cwd": request.cwd})
        # Select the agent first: model controls/variants can depend on it.
        for key, value in (("mode", options), ("model", RUNTIME_MODEL)):
            control = client.request(
                "session/set_config_option",
                build_set_config_option_params(
                    protocol_version=self.protocol_version,
                    session_id=parser.session_id,
                    config_id=key,
                    value=select_option(control, key, value),
                    option_kind="select",
                ),
            )
        self.session_id = parser.session_id
