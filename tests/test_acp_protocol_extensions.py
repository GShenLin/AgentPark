"""End-to-end unit and API tests for ACP v1 protocol extensions."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.harness.acp_client import AcpClient
from src.harness.acp_content import build_acp_prompt_blocks
from src.harness.acp_controls import apply_control_value, controls
from src.harness.acp_events import AcpEvents
from src.harness.acp_host import AcpClientRpcError, AcpHostCapabilities
from src.harness.acp_sessions import resolve_acp_working_directory
from src.harness.acp_turn import run_acp_turn
from src.harness.adapters import acp_agent
from src.harness.events import HarnessEvents
from src.harness.node import HarnessNode
from src.harness.process_manager import HarnessProcesses
from src.node_storage.node_conversation_usage import conversation_token_usage
from src.node_storage.node_session_store import DEFAULT_SESSION_ID, session_directory
from src.web_backend.node_runtime_events.sink import NodeRuntimeEventSink


@contextmanager
def _noop_lease(_name: str):
    yield


def _setup_test_app(tmp_path, monkeypatch):
    import src.access_policy as access_policy
    import src.web_backend as backend
    from src.node_storage import runtime_paths
    from src.web_backend.graph_runner_runtime import GraphRunnerRuntime

    monkeypatch.setattr(runtime_paths, "_get_graphs_dir", lambda: str(tmp_path / "memories"))
    monkeypatch.setattr(runtime_paths, "_get_runtime_root", lambda: str(tmp_path))
    monkeypatch.setattr(access_policy, "get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(GraphRunnerRuntime, "_ensure_graph_runner", lambda *args: None)
    monkeypatch.setattr(GraphRunnerRuntime, "_wake_graph_runner", lambda *args: None)
    (tmp_path / "memories" / "default").mkdir(parents=True, exist_ok=True)
    (tmp_path / "memories" / "default" / "config.json").write_text(
        json.dumps({"id": "default", "name": "Default", "output_routes": {}}),
        encoding="utf-8",
    )
    client = TestClient(backend.create_app(), client=("127.0.0.1", 12345))
    created = client.post("/api/nodes/instances", json={
        "node_id": "acp-ext",
        "type_id": "acp_agent_node",
        "graph_id": "default",
        "ui": {"grid_x": 0, "grid_y": 0},
    })
    assert created.status_code == 200, created.text
    config_path = tmp_path / "memories" / "default" / "acp-ext" / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["acp_config"] = {"target": "opencode", "selections": {}}
    config_path.write_text(json.dumps(config), encoding="utf-8")
    return client, config_path


def test_acp_file_mentions_resolve_custom_and_default_workspace(tmp_path, monkeypatch):
    from src.workspace_file_index import WorkspaceFileIndexes
    from tests.test_workspace_file_index import ready
    import src.web_backend.node_file_mentions as file_mentions_mod

    client, config_path = _setup_test_app(tmp_path, monkeypatch)
    indexes = WorkspaceFileIndexes()
    monkeypatch.setattr(file_mentions_mod, "workspace_file_indexes", indexes)

    default_ws = Path(resolve_acp_working_directory(str(config_path), json.loads(config_path.read_text(encoding="utf-8"))))
    (default_ws / "hello.ts").write_text("export const x = 1\n", encoding="utf-8")
    ready(indexes, default_ws)
    res1 = client.get("/api/nodes/instances/acp-ext/file-choices", params={"graph_id": "default", "query": "hello"})
    assert res1.status_code == 200, res1.text
    assert res1.json()["root"] == str(default_ws)
    assert any(f["name"] == "hello.ts" for f in res1.json()["files"])

    custom_ws = tmp_path / "custom-acp-ws"
    custom_ws.mkdir()
    (custom_ws / "custom.py").write_text("print(1)\n", encoding="utf-8")
    ready(indexes, custom_ws)
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    config_path.write_text(json.dumps({**cfg, "working_path": str(custom_ws)}), encoding="utf-8")
    res2 = client.get("/api/nodes/instances/acp-ext/file-choices", params={"graph_id": "default", "query": "custom"})
    assert res2.status_code == 200, res2.text
    assert res2.json()["root"] == str(custom_ws.resolve())
    assert any(f["name"] == "custom.py" for f in res2.json()["files"])


def test_acp_mcp_server_injection_and_host_capabilities(tmp_path, monkeypatch):
    seen_params = []
    client_reqs = []

    class FakeClient:
        def __init__(self, argv, *, on_update, on_client_request=None, on_close=None, **kwargs):
            self.on_update = on_update
            self.on_client_request = on_client_request
            self.on_close = on_close

        def is_alive(self):
            return True

        def request(self, method, params):
            if method == "initialize":
                assert params["clientCapabilities"]["fs"] == {"readTextFile": True, "writeTextFile": True}
                assert params["clientCapabilities"]["terminal"] is True
                return {"protocolVersion": 1, "agentCapabilities": {"loadSession": True, "promptCapabilities": {"image": True}}}
            seen_params.append((method, params))
            return {"sessionId": "acp-s1", "configOptions": []}

        def close(self):
            if self.on_close:
                self.on_close()

    monkeypatch.setattr(acp_agent, "AcpClient", FakeClient)
    monkeypatch.setattr(
        acp_agent,
        "build_acp_mcp_servers",
        lambda req, **kw: [{"name": "agentpark", "command": "py", "args": [], "env": []}],
    )
    adapter = acp_agent.Adapter()
    req = SimpleNamespace(
        state_dir=tmp_path / "state",
        cwd=str(tmp_path),
        cancel_source=None,
        connect_agentpark_mcp=True,
        mcp_servers=("agentpark",),
        graph_id="g1",
        node_instance_id="n1",
    )
    adapter.open(req, [], {}, ("opencode", {}), HarnessEvents("acp_agent", "acp:native", None))
    assert seen_params[0][0] == "session/new"
    assert seen_params[0][1]["mcpServers"][0]["name"] == "agentpark"

    # Also verify live host reverse-RPC over AcpClient subprocess.
    host = AcpHostCapabilities(tmp_path)
    out_file = tmp_path / "sub" / "note.txt"
    source = """import sys, json
req = json.loads(input())
path = %r
print(json.dumps({"jsonrpc":"2.0","id":"w1","method":"fs/write_text_file","params":{"path":path,"content":"line1\\nline2\\nline3\\n"}}))
assert json.loads(input())["result"] == {}
print(json.dumps({"jsonrpc":"2.0","id":"r1","method":"fs/read_text_file","params":{"path":path,"line":2,"limit":1}}))
assert json.loads(input())["result"]["content"] == "line2\\n"
print(json.dumps({"jsonrpc":"2.0","id":"esc","method":"fs/read_text_file","params":{"path":%r}}))
err = json.loads(input())["error"]
assert err["code"] == -32602
print(json.dumps({"jsonrpc":"2.0","id":"tc","method":"terminal/create","params":{"command":sys.executable,"args":["-c","print('term-ok')"]}}))
tid = json.loads(input())["result"]["terminalId"]
print(json.dumps({"jsonrpc":"2.0","id":"tw","method":"terminal/wait_for_exit","params":{"terminalId":tid}}))
assert json.loads(input())["result"]["exitCode"] == 0
print(json.dumps({"jsonrpc":"2.0","id":"to","method":"terminal/output","params":{"terminalId":tid}}))
out = json.loads(input())["result"]
assert "term-ok" in out["output"] and out["exitStatus"]["exitCode"] == 0
print(json.dumps({"jsonrpc":"2.0","id":"tr","method":"terminal/release","params":{"terminalId":tid}}))
assert json.loads(input())["result"] == {}
print(json.dumps({"jsonrpc":"2.0","id":req["id"],"result":{"stopReason":"end_turn"}}))
""" % (str(out_file), str(tmp_path.parent / "outside.txt"))
    real_client = AcpClient(
        [sys.executable, "-u", "-c", source],
        cwd=str(tmp_path),
        env=dict(sys.modules["os"].environ, PYTHONIOENCODING="utf-8"),
        on_update=lambda p: client_reqs.append(p),
        on_client_request=host.handle_request,
        on_close=host.close,
    )
    try:
        res = real_client.request("session/prompt", {"sessionId": "s1"})
        assert res["stopReason"] == "end_turn"
        assert out_file.read_text(encoding="utf-8") == "line1\nline2\nline3\n"
    finally:
        real_client.close()


def test_acp_multimodal_usage_and_plan_projection(tmp_path):
    img = tmp_path / "sample.png"
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    img.write_bytes(png_bytes)
    doc = tmp_path / "notes.md"
    doc.write_text("# Spec\n", encoding="utf-8")

    envelope = {
        "role": "user",
        "parts": [
            {"type": "text", "text": "Inspect"},
            {"type": "resource", "resource": {"uri": str(img), "kind": "image", "mime": "image/png", "name": "sample.png"}},
            {"type": "resource", "resource": {"uri": str(doc), "kind": "doc", "mime": "text/markdown", "name": "notes.md"}},
        ],
    }
    blocks = build_acp_prompt_blocks("Inspect", envelope, prompt_capabilities={"image": True, "embeddedContext": True})
    assert blocks[0] == {"type": "text", "text": "Inspect"}
    assert blocks[1]["type"] == "image" and base64.b64decode(blocks[1]["data"]) == png_bytes
    assert blocks[2]["type"] == "resource" and blocks[2]["resource"]["text"] == "# Spec\n"

    # Test response projection: media chunk + plan + usage_update -> sink + usage stats.
    live_activities = []
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    sink = NodeRuntimeEventSink(
        graph_id="g",
        node_id="n",
        node_type_id="acp_agent_node",
        config_path=str(config_path),
        trace_id="trace-1",
        depth=0,
        stream_last_text="",
        log_graph_event=lambda *a, **kw: None,
        append_tool_call_entry=lambda *a, **kw: None,
        update_live_activity=lambda g, n, block, **kw: live_activities.append(block),
        conversation_directory=str(tmp_path),
    )
    events = HarnessEvents("acp_agent", "acp:native", sink.handle)
    acp_events = AcpEvents(events, artifacts_dir=tmp_path / "artifacts")
    acp_events.bind("s1")
    acp_events.handle({
        "sessionId": "s1",
        "update": {
            "sessionUpdate": "plan",
            "entries": [
                {"content": "Read workspace", "status": "completed", "priority": "high"},
                {"content": "Write fix", "status": "in_progress", "priority": "medium"},
            ],
        },
    })
    assert live_activities[-1]["type"] == "plan"
    assert live_activities[-1]["status"] == "in_progress"
    assert len(live_activities[-1]["details"]["entries"]) == 2

    acp_events.handle({
        "sessionId": "s1",
        "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "image", "mimeType": "image/png", "data": base64.b64encode(png_bytes).decode("ascii")},
        },
    })
    acp_events.handle({
        "sessionId": "s1",
        "update": {
            "sessionUpdate": "usage_update",
            "usage": {"inputTokens": 120, "outputTokens": 45, "totalTokens": 165},
            "used": 1024,
            "size": 8192,
            "cost": {"amount": 0.01, "currency": "USD"},
        },
    })
    result = acp_events.finish({"stopReason": "end_turn"})
    assert result.metadata["output_parts"][0]["type"] == "resource"
    assert Path(result.metadata["output_parts"][0]["resource"]["uri"]).read_bytes() == png_bytes
    assert result.metadata["response_metadata"]["acp_plan"][0]["content"] == "Read workspace"
    assert result.metadata["response_metadata"]["acp_usage"]["context_used"] == 1024

    usage_by_trace = conversation_token_usage(str(tmp_path))
    assert usage_by_trace["trace-1"]["input_tokens"]["total"] == 120
    assert usage_by_trace["trace-1"]["output_tokens"]["total"] == 45


def test_acp_controls_modes_slash_commands_and_api(tmp_path, monkeypatch):
    client, config_path = _setup_test_app(tmp_path, monkeypatch)
    sess_dir = session_directory(str(config_path), DEFAULT_SESSION_ID)
    calls = []

    class FakeControlClient:
        def is_alive(self):
            return True

        def request(self, method, params):
            calls.append((method, params))
            if method == "session/set_config_option":
                return {
                    "configOptions": [
                        {"id": "fast", "type": "boolean", "name": "Fast", "currentValue": params["value"]},
                        {"id": "model", "type": "select", "name": "Model", "currentValue": "m1",
                         "options": [{"value": "m1", "name": "Model 1"}]},
                    ]
                }
            if method == "session/set_mode":
                return {}
            raise AssertionError(method)

    # Test boolean + modes fallback in controls() & apply_control_value().
    parsed = controls({
        "configOptions": [
            {"id": "fast", "type": "boolean", "name": "Fast", "currentValue": False},
            {"id": "model", "type": "select", "name": "Model", "currentValue": "m1",
             "options": [{"value": "m1", "name": "Model 1"}]},
        ],
        "modes": {
            "currentModeId": "code",
            "availableModes": [{"id": "code", "name": "Code"}, {"id": "plan", "name": "Plan"}],
        },
    })
    assert parsed["fast"]["type"] == "boolean"
    assert parsed["mode"]["setter"] == "set_mode"
    updated_mode = apply_control_value(FakeControlClient(), "s1", parsed, "mode", "plan")
    assert updated_mode["mode"]["current"] == "plan"

    # Test API GET/POST acp-state and acp-controls using a resident adapter on HarnessProcesses.
    class FakeAcpAdapter:
        def __init__(self):
            from src.harness.acp_session_state import AcpSessionState
            self.client = FakeControlClient()
            self.session_id = "s1"
            self.state_dir = sess_dir / "state"
            self.session_state = AcpSessionState(
                target_id="opencode",
                session_id="s1",
                controls=list(parsed.values()),
                commands=[{"name": "compact", "description": "Compact context", "input_hint": ""}],
            )

        def is_alive(self):
            return True

        def prepare(self, _ctx):
            return None

        def set_control(self, config_id, value):
            fields = {f["id"]: dict(f) for f in self.session_state.controls}
            nxt = apply_control_value(self.client, self.session_id, fields, config_id, value)
            self.session_state.controls = list(nxt.values())
            self.session_state.selections[config_id] = value
            return self.session_state.to_dict()

        def close(self):
            pass

    manager = HarnessProcesses()
    monkeypatch.setattr(HarnessProcesses, "_instance", manager)
    monkeypatch.setattr("src.harness.install_manager.install_root", lambda hid: tmp_path / "inst" / hid)
    (tmp_path / "inst").mkdir(parents=True, exist_ok=True)
    with manager.lock:
        entry = manager._entry("acp_agent", str(sess_dir))
        entry.adapter = FakeAcpAdapter()
        entry.state = "ready"

    state_res = client.get(f"/api/nodes/instances/acp-ext/sessions/{DEFAULT_SESSION_ID}/acp-state?graph_id=default")
    assert state_res.status_code == 200, state_res.text
    assert state_res.json()["commands"][0]["name"] == "compact"

    ctrl_res = client.post(
        f"/api/nodes/instances/acp-ext/sessions/{DEFAULT_SESSION_ID}/acp-controls?graph_id=default",
        json={"config_id": "fast", "value": True},
    )
    assert ctrl_res.status_code == 200, ctrl_res.text
    assert next(c["current"] for c in ctrl_res.json()["controls"] if c["id"] == "fast") is True
    manager.close_all()


def test_acp_session_fork_and_list_load_integration(tmp_path, monkeypatch):
    from src.harness.config import load_cli_request
    from src.harness.contracts import HarnessContext

    client, config_path = _setup_test_app(tmp_path, monkeypatch)
    sess_dir = session_directory(str(config_path), DEFAULT_SESSION_ID)
    req = load_cli_request("acp_agent", HarnessContext(str(config_path), str(sess_dir), {"access_role": "developer"}))
    req.state_dir.mkdir(parents=True, exist_ok=True)
    (req.state_dir / "session.json").write_text(json.dumps({"session_id": "native-a", "cwd": req.cwd}), encoding="utf-8")

    class FakeSessionClient:
        def __init__(self, *args, on_update=None, **kwargs):
            self.on_update = on_update

        def request(self, method, params):
            if method == "initialize":
                return {
                    "protocolVersion": 1,
                    "agentCapabilities": {
                        "loadSession": True,
                        "sessionCapabilities": {"list": {}, "fork": {}},
                    },
                }
            if method == "session/list":
                return {
                    "sessions": [{"sessionId": "native-b", "title": "Fix bug", "cwd": req.cwd, "updatedAt": "2026-12-07T10:00:00Z"}],
                }
            if method == "session/load":
                self.on_update({"sessionId": params["sessionId"], "update": {"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": "Hi ACP"}}})
                self.on_update({"sessionId": params["sessionId"], "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Loaded reply"}}})
                return {}
            if method == "session/fork":
                assert params["sessionId"] == "native-a"
                return {"sessionId": "native-forked"}
            raise AssertionError(method)

        def close(self):
            pass

    monkeypatch.setattr("src.harness.acp_sessions.AcpClient", FakeSessionClient)
    monkeypatch.setattr("src.harness.acp_sessions.runtime_lease", _noop_lease)
    monkeypatch.setattr("src.harness.acp_sessions.command_argv", lambda _id: ["stub"])

    # 1. session/fork copy succeeds and writes new session.json
    copy_res = client.post(f"/api/nodes/instances/acp-ext/sessions/{DEFAULT_SESSION_ID}/copy?graph_id=default")
    assert copy_res.status_code == 200, copy_res.text
    copied_id = copy_res.json()["id"]
    copied_req = load_cli_request(
        "acp_agent",
        HarnessContext(str(config_path), str(session_directory(str(config_path), copied_id)), {"access_role": "developer"}),
    )
    assert json.loads((copied_req.state_dir / "session.json").read_text(encoding="utf-8"))["session_id"] == "native-forked"

    # 2. session/list lists native ACP sessions
    listed = client.get("/api/nodes/instances/acp-ext/cli-sessions", params={"graph_id": "default", "session_id": DEFAULT_SESSION_ID})
    assert listed.status_code == 200, listed.text
    assert listed.json()["supported"] is True
    assert listed.json()["sessions"][0]["id"] == "native-b"

    # 3. selecting native-b replays session/load messages into AgentPark history
    selected = client.post(
        "/api/nodes/instances/acp-ext/cli-sessions/select",
        params={"graph_id": "default", "node_session_id": DEFAULT_SESSION_ID},
        json={"session_id": "native-b"},
    )
    assert selected.status_code == 200, selected.text
    assert selected.json()["active_session_id"] == "native-b"
    history = client.get(f"/api/nodes/instances/acp-ext/sessions/{DEFAULT_SESSION_ID}/history?graph_id=default")
    assert history.status_code == 200
    texts = [m["parts"][0]["text"] for m in history.json()["messages"]]
    assert texts == ["Hi ACP", "Loaded reply"]


def test_acp_v2_session_list_read_fork_and_unconfigured_target(tmp_path, monkeypatch):
    from src.harness.acp_client import AcpRemoteError
    from src.harness.config import load_cli_request
    from src.harness.contracts import HarnessContext

    client, config_path = _setup_test_app(tmp_path, monkeypatch)
    sess_dir = session_directory(str(config_path), DEFAULT_SESSION_ID)
    req = load_cli_request("acp_agent", HarnessContext(str(config_path), str(sess_dir), {"access_role": "developer"}))
    req.state_dir.mkdir(parents=True, exist_ok=True)
    (req.state_dir / "session.json").write_text(json.dumps({"session_id": "v2-a", "cwd": req.cwd}), encoding="utf-8")

    # Enable companion MCP so we verify v2 stdio MCP shape (`type: "stdio"`) on fork/resume.
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    cfg["mcp_servers"] = ["agentpark"]
    config_path.write_text(json.dumps(cfg), encoding="utf-8")

    seen_calls: list[tuple[str, dict]] = []
    mode = {"session_read": True, "list_missing": False}

    class FakeV2SessionClient:
        def __init__(self, *args, on_update=None, **kwargs):
            self.on_update = on_update
            self.protocol_version = 1

        def request(self, method, params):
            seen_calls.append((method, params))
            if method == "initialize":
                meta = {"steering": {"supported": True}}
                if mode["session_read"]:
                    meta["sessionRead"] = {"supported": True}
                return {
                    "protocolVersion": 2,
                    "info": {"name": "@agentclientprotocol/codex-acp", "version": "2.18.0"},
                    "capabilities": {
                        "session": {
                            "prompt": {"image": {}, "embeddedContext": {}},
                            "mcp": {"stdio": {}, "http": {}},
                            "fork": {},
                        },
                    },
                    "_meta": meta,
                }
            if method == "session/list":
                if mode["list_missing"]:
                    raise AcpRemoteError("session/list", {"code": -32601, "message": "Method not found"})
                return {
                    "sessions": [
                        {"sessionId": "v2-b", "title": "V2 Thread", "cwd": req.cwd, "updatedAt": "2026-12-30T08:00:00Z"},
                    ],
                }
            if method == "_session/read":
                sid = params["sessionId"]
                self.on_update({"sessionId": sid, "update": {"sessionUpdate": "user_message", "messageId": "u1", "content": []}})
                self.on_update({"sessionId": sid, "update": {"sessionUpdate": "user_message_chunk", "messageId": "u1", "content": {"type": "text", "text": "Question"}}})
                self.on_update({"sessionId": sid, "update": {"sessionUpdate": "agent_message", "messageId": "a1", "content": []}})
                self.on_update({"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "messageId": "a1", "content": {"type": "text", "text": "Checking..."}}})
                self.on_update({"sessionId": sid, "update": {"sessionUpdate": "agent_message", "messageId": "a2", "content": []}})
                self.on_update({"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "messageId": "a2", "content": {"type": "text", "text": "Final answer"}}})
                return {}
            if method == "session/resume":
                assert params["mcpServers"] and params["mcpServers"][0]["type"] == "stdio"
                return {}
            if method == "session/fork":
                assert params["sessionId"] == "v2-a"
                assert params["mcpServers"] and params["mcpServers"][0]["type"] == "stdio"
                return {"sessionId": "v2-forked"}
            raise AssertionError(method)

        def close(self):
            pass

    monkeypatch.setattr("src.harness.acp_sessions.AcpClient", FakeV2SessionClient)
    monkeypatch.setattr("src.harness.acp_sessions.runtime_lease", _noop_lease)
    monkeypatch.setattr("src.harness.acp_sessions.command_argv", lambda _id: ["stub"])

    # 1. ACP v2 session/list works without v1 sessionCapabilities.list
    listed = client.get("/api/nodes/instances/acp-ext/cli-sessions", params={"graph_id": "default", "session_id": DEFAULT_SESSION_ID})
    assert listed.status_code == 200, listed.text
    assert listed.json()["supported"] is True
    assert listed.json()["active_session_id"] == "v2-a"
    assert [row["id"] for row in listed.json()["sessions"]] == ["v2-b"]

    # 2. ACP v2 session/fork uses capabilities.session.fork and v2 MCP server schema
    copy_res = client.post(f"/api/nodes/instances/acp-ext/sessions/{DEFAULT_SESSION_ID}/copy?graph_id=default")
    assert copy_res.status_code == 200, copy_res.text
    copied_req = load_cli_request(
        "acp_agent",
        HarnessContext(str(config_path), str(session_directory(str(config_path), copy_res.json()["id"])), {"access_role": "developer"}),
    )
    assert json.loads((copied_req.state_dir / "session.json").read_text(encoding="utf-8"))["session_id"] == "v2-forked"

    # 3. ACP v2 _session/read replays separate user/assistant envelopes cleanly
    selected = client.post(
        "/api/nodes/instances/acp-ext/cli-sessions/select",
        params={"graph_id": "default", "node_session_id": DEFAULT_SESSION_ID},
        json={"session_id": "v2-b"},
    )
    assert selected.status_code == 200, selected.text
    assert selected.json()["active_session_id"] == "v2-b"
    history = client.get(f"/api/nodes/instances/acp-ext/sessions/{DEFAULT_SESSION_ID}/history?graph_id=default")
    assert history.status_code == 200
    assert [(m["role"], m["parts"][0]["text"]) for m in history.json()["messages"]] == [
        ("user", "Question"),
        ("assistant", "Checking..."),
        ("assistant", "Final answer"),
    ]

    # 4. ACP v2 without _meta.sessionRead falls back to session/resume with v2 MCP servers
    mode["session_read"] = False
    selected_resume = client.post(
        "/api/nodes/instances/acp-ext/cli-sessions/select",
        params={"graph_id": "default", "node_session_id": DEFAULT_SESSION_ID},
        json={"session_id": "v2-b"},
    )
    assert selected_resume.status_code == 200, selected_resume.text
    assert any(method == "session/resume" for method, _ in seen_calls)

    # 5. ACP v2 returning -32601 on session/list degrades to supported=False cleanly
    mode["list_missing"] = True
    listed_missing = client.get("/api/nodes/instances/acp-ext/cli-sessions", params={"graph_id": "default", "session_id": DEFAULT_SESSION_ID})
    assert listed_missing.status_code == 200, listed_missing.text
    assert listed_missing.json()["supported"] is False

    # 6. Unconfigured ACP node (empty target) returns supported=False instead of 500
    cfg["acp_config"] = {"target": "", "selections": {}}
    config_path.write_text(json.dumps(cfg), encoding="utf-8")
    listed_unconfigured = client.get("/api/nodes/instances/acp-ext/cli-sessions", params={"graph_id": "default", "session_id": DEFAULT_SESSION_ID})
    assert listed_unconfigured.status_code == 200, listed_unconfigured.text
    assert listed_unconfigured.json()["supported"] is False
