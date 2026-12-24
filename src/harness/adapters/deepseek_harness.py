from __future__ import annotations

import json

from src.harness.acp_client import AcpClient
from src.harness.acp_controls import initialize
from src.harness.acp_events import AcpEvents
from src.harness.acp_protocol import ACP_PROTOCOL_V1, build_set_config_option_params
from .cli_session import string_field, write_json
from .deepseek_config import configure_runtime
from .resident_acp import ResidentAcpAdapter


class Adapter(ResidentAcpAdapter):
    harness_id = "deepseek_harness"

    def open(self, request, argv, env, options, events):
        home = request.state_dir / "home"
        home.mkdir(exist_ok=True)
        env["DSH_HOME"] = str(home)
        overlay = configure_runtime(home, request.binding.model_id, self.lease.base_url)
        parser = AcpEvents(events)
        self.client = client = AcpClient([*argv, "--profile", "acp", "--patch", str(overlay)],
                           cwd=request.cwd, env=env,
                           cancel_source=request.cancel_source, on_update=parser.handle)
        state_path = request.state_dir / "session.json"
        initialized = initialize(client)
        self.protocol_version = int(initialized.get("protocolVersion") or ACP_PROTOCOL_V1)
        client.protocol_version = self.protocol_version
        parser.protocol_version = self.protocol_version
        params = {"cwd": request.cwd, "mcpServers": []}
        if state_path.exists():
            parser.session_id = string_field(json.loads(state_path.read_text(encoding="utf-8")), "session_id")
            client.request("session/resume", {**params, "sessionId": parser.session_id})
        else:
            session = client.request("session/new", params)
            parser.bind(string_field(session, "sessionId"))
        if not parser.session_id:
            raise ValueError("DeepSeek Harness returned an empty session id.")
        write_json(state_path, {"session_id": parser.session_id})
        client.request(
            "session/set_config_option",
            build_set_config_option_params(
                protocol_version=self.protocol_version,
                session_id=parser.session_id,
                config_id="model",
                value=json.dumps(["agentpark", request.binding.model_id], separators=(",", ":")),
                option_kind="select",
            ),
        )
        self.session_id = parser.session_id
