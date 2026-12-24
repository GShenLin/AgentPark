"""MiniMax Code ACP lifecycle; Provider credentials remain in AgentPark's gateway."""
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
from .minimax_config import configure_home, model_selection, permission_selection
from .resident_acp import ResidentAcpAdapter


class Adapter(ResidentAcpAdapter):
    harness_id = "minimax_code"

    def open(self, request, argv, env, options, events):
        configure_home(request, self.lease, env)
        parser = AcpEvents(events)
        state_path = request.state_dir / "session.json"
        if state_path.exists():
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                raise ValueError("MiniMax Code session state must be an object.")
            parser.bind(string_field(state, "session_id"))
        self.client = client = AcpClient([*argv, "acp"], cwd=request.cwd, env=env,
                           cancel_source=request.cancel_source, on_update=parser.handle)
        initialized = initialize(client)
        self.protocol_version = int(initialized.get("protocolVersion") or ACP_PROTOCOL_V1)
        client.protocol_version = self.protocol_version
        parser.protocol_version = self.protocol_version
        agent = initialized.get("agentCapabilities", {})
        if not supports_session_resume(self.protocol_version, agent) or not supports_session_close(self.protocol_version, agent):
            raise ValueError("MiniMax Code requires ACP session resume and close capabilities.")
        params = {"cwd": request.cwd, "mcpServers": []}
        if parser.session_id:
            control = client.request("session/resume", {**params, "sessionId": parser.session_id})
        else:
            control = client.request("session/new", params)
            parser.bind(string_field(control, "sessionId"))
            write_json(state_path, {"session_id": parser.session_id})
        client.request(
            "session/set_config_option",
            build_set_config_option_params(
                protocol_version=self.protocol_version,
                session_id=parser.session_id,
                config_id="permissionMode",
                value=permission_selection(control, request.permission_mode),
                option_kind="select",
            ),
        )
        client.request(
            "session/set_config_option",
            build_set_config_option_params(
                protocol_version=self.protocol_version,
                session_id=parser.session_id,
                config_id="model",
                value=model_selection(control, request.binding.model_id),
                option_kind="select",
            ),
        )
        if request.reasoning_effort:
            client.request(
                "session/set_config_option",
                build_set_config_option_params(
                    protocol_version=self.protocol_version,
                    session_id=parser.session_id,
                    config_id="thinkingEffort",
                    value=request.reasoning_effort,
                    option_kind="select",
                ),
            )
        self.session_id = parser.session_id
