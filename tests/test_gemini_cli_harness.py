from __future__ import annotations

import json
from pathlib import Path

import pytest

from nodes.gemini_cli_node import Node
from src.harness.adapters.gemini_cli import Adapter
from src.harness.adapters.gemini_cli_config import gemini_cli_options
from src.harness.config import load_cli_request
from src.harness.contracts import HarnessContext
from src.harness.memory_reset import clear_harness_memory


def _ctx(tmp_path: Path, **values) -> HarnessContext:
    return HarnessContext(
        str(tmp_path / "config.json"),
        str(tmp_path),
        {"working_path": str(tmp_path), **values},
    )


def test_gemini_cli_node_schema_defaults_to_native_and_supports_mcp(monkeypatch):
    monkeypatch.setattr(
        "src.config_loader.ConfigLoader.get_provider_catalog",
        lambda self: {"g": {"type": "gemini", "model": "gemini-2.5-pro", "models": ["gemini-2.5-pro"], "supportmode": ["chat"]}},
    )
    node = Node()
    schema = node.get_config_schema({"provider_id": "g"})
    assert node.config_defaults["auth_mode"] == "native"
    assert schema["auth_mode"]["default"] == "native"
    assert schema["provider_id"]["visible_when"] == {"field": "auth_mode", "equals": "provider"}
    assert schema["native_model"]["visible_when"] == {"field": "auth_mode", "equals": "native"}
    assert "connect_agentpark_mcp" in schema
    assert "approval_mode" in schema


@pytest.mark.parametrize("bad_mode", ["invalid", 123, True])
def test_gemini_cli_invalid_approval_mode_rejected(tmp_path, bad_mode):
    with pytest.raises(ValueError, match="approval_mode"):
        gemini_cli_options(_ctx(tmp_path, approval_mode=bad_mode))


def test_gemini_cli_native_mode_env_and_acp_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTPARK_HARNESS_TOKEN", "stale-token")
    monkeypatch.setattr("src.harness.adapters.resident.command_argv", lambda _: ["gemini"])
    monkeypatch.setattr("src.mcp.bridge_endpoint.resolve_local_mcp_endpoint", lambda: "http://127.0.0.1:8766/mcp")
    monkeypatch.setattr("src.mcp.harness_bridge.resolve_local_mcp_endpoint", lambda: "http://127.0.0.1:8766/mcp")

    spawned = []

    class FakeAcpClient:
        def __init__(self, argv, *, on_update, **kwargs):
            self.argv = argv
            self.cwd = kwargs.get("cwd")
            self.env = kwargs.get("env")
            self.on_update = on_update
            self.requests = []
            self.closed = False
            spawned.append(self)

        def set_cancel_source(self, source):
            pass

        def is_alive(self):
            return not self.closed

        def close(self):
            self.closed = True

        def notify(self, method, params):
            self.requests.append((method, params))

        def request(self, method, params, **kwargs):
            self.requests.append((method, params))
            if method == "initialize":
                return {
                    "protocolVersion": 1,
                    "agentCapabilities": {"loadSession": True, "sessionCapabilities": {"resume": {}}},
                }
            if method in {"session/new", "session/resume"}:
                return {"sessionId": "gem-sess-1"}
            if method == "session/prompt":
                sid = params["sessionId"]
                self.on_update(
                    {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "messageId": "m1",
                            "content": {"type": "text", "text": "done from gemini"},
                        },
                    }
                )
                return {"stopReason": "end_turn"}
            raise AssertionError(f"Unexpected method {method}")

    monkeypatch.setattr("src.harness.adapters.gemini_cli.AcpClient", FakeAcpClient)

    adapter = Adapter()
    ctx = _ctx(
        tmp_path,
        auth_mode="native",
        native_model="gemini-2.5-pro",
        approval_mode="yolo",
        connect_agentpark_mcp=True,
        graph_id="g-mcp",
        node_instance_id="gemini_node_1",
    )
    result = adapter.run("hello", ctx)
    assert result.text == "done from gemini"
    assert adapter.lease is None
    client = spawned[0]
    assert client.argv == ["gemini", "--acp", "--approval-mode", "yolo", "--model", "gemini-2.5-pro"]
    assert "AGENTPARK_HARNESS_TOKEN" not in client.env
    new_req = next(p for m, p in client.requests if m == "session/new")
    assert len(new_req["mcpServers"]) == 1
    assert new_req["mcpServers"][0]["name"] == "agentpark"
    assert any(e["name"] == "AGENTPARK_GRAPH_ID" and e["value"] == "g-mcp" for e in new_req["mcpServers"][0]["env"])

    # Closing and re-running resumes the persisted session id.
    adapter.close()
    assert adapter.run("next", ctx).text == "done from gemini"
    assert any(m == "session/resume" and p["sessionId"] == "gem-sess-1" for m, p in spawned[1].requests)
    adapter.close()

    # Memory reset clears the .harness/gemini_cli state directory while keeping user files.
    user_file = tmp_path / "keep.txt"
    user_file.write_text("ok", encoding="utf-8")
    req = load_cli_request("gemini_cli", ctx)
    assert req.state_dir.exists()
    clear_harness_memory(str(tmp_path), {"type_id": "gemini_cli_node"})
    assert not req.state_dir.exists()
    assert user_file.read_text(encoding="utf-8") == "ok"


def test_gemini_cli_provider_mode_rejects_non_gemini_and_configures_vertex(tmp_path, monkeypatch):
    from src.harness.adapters.gemini_cli_config import build_gemini_cli_env

    monkeypatch.setattr(
        "src.config_loader.ConfigLoader.get_provider_config",
        lambda self, key: (
            {
                "id": key,
                "type": "openai",
                "model": "gpt-4o",
                "supportmode": ["chat"],
                "apiKey": "k",
                "baseUrl": "https://api.openai.com/v1",
            }
            if key == "bad"
            else {
                "id": key,
                "type": "gemini",
                "authMode": "vertex_adc",
                "vertexProject": "proj-1",
                "vertexLocation": "global",
                "model": "gemini-2.5-pro",
                "supportmode": ["chat"],
            }
        ),
    )

    bad_req = load_cli_request("gemini_cli", _ctx(tmp_path, auth_mode="provider", provider_id="bad"))
    with pytest.raises(ValueError, match="requires a Gemini provider"):
        build_gemini_cli_env({}, bad_req)

    good_req = load_cli_request("gemini_cli", _ctx(tmp_path, auth_mode="provider", provider_id="vtx"))
    env = build_gemini_cli_env({"GEMINI_API_KEY": "should-clear"}, good_req)
    assert env["GOOGLE_GENAI_USE_VERTEXAI"] == "true"
    assert env["GOOGLE_CLOUD_PROJECT"] == "proj-1"
    assert env["GOOGLE_CLOUD_LOCATION"] == "global"
    assert "GEMINI_API_KEY" not in env
