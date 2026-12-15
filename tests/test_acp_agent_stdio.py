"""Cross the actual JSONL process, native Agent node and curl provider boundary."""
from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from shutil import copytree
import sys
import threading
import time

import pytest

from src.harness.acp_client import AcpClient, AcpRemoteError
from src.harness.acp_controls import controls, initialize
from src.harness.contracts import HarnessContext
from src.harness.install_manager import command_argv
from src.harness.process_manager import HarnessProcesses
from src.user_interaction_store import read_interaction_request, submit_interaction_response


def write(path, data):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def text(value):
    return {"type": "text", "text": value}


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTPARK_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.delenv("AGENTPARK_CONFIG_PATH", raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    for name in ("node-memory", "user-interaction"):
        relative = Path(".agents/skills") / name
        copytree(Path(__file__).resolve().parents[1] / relative, tmp_path / relative)
    seen, waiting, release = [], threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(payload)
            if "WAIT_HERE" in json.dumps(payload):
                waiting.set()
                release.wait(12)
                return
            if self.path == "/v1/responses":
                response = {"id": "resp-1", "output": [{"type": "message", "content": [
                    {"type": "output_text", "text": "ok"}]}]}
                event = {"type": "response.completed", "response": response}
                body = ("data: " + json.dumps(event) + "\n\ndata: [DONE]\n\n").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            chunks = [
                {"index": 0, "delta": {"role": "assistant", "content": "你好"}, "finish_reason": None},
                {"index": 0, "delta": {"content": "✓"}, "finish_reason": None},
                {"index": 0, "delta": {}, "finish_reason": "stop"},
            ]
            if len(seen) == 1 and "ASK_FORM" in json.dumps(payload):
                tool = {"name": "ask_user", "arguments": json.dumps({
                    "title": "Choose", "fields": [{"id": "choice", "type": "select", "label": "Pick one",
                                                   "options": [{"value": "green", "label": "Green"}]}],
                })}
            elif len(seen) == 1 and "READ_BUFFER" in json.dumps(payload):
                tool = {"name": "acp_read_text_file", "arguments": json.dumps({"path": "test.txt"})}
            else:
                tool = None
            if tool:
                chunks = [
                    {"index": 0, "delta": {"role": "assistant", "tool_calls": [
                        {"index": 0, "type": "function", "id": "call-1", "function": tool},
                    ]}, "finish_reason": None},
                    {"index": 0, "delta": {}, "finish_reason": "tool_calls"},
                ]
            frames = [{"id": "chat", "choices": [chunk]} for chunk in chunks]
            frames[-1]["usage"] = {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25}
            body = ("".join("data: " + json.dumps(frame) + "\n\n" for frame in frames) + "data: [DONE]\n\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    write(tmp_path / "config/modelProvider.json", {"providers": {
        "test": {"type": "openai", "models": ["first", "second"], "supportmode": ["chat"],
                 "apiKey": "stub", "baseUrl": f"http://127.0.0.1:{server.server_port}/v1", "streamEnabled": True},
    }})
    write(tmp_path / "config/config.json", {})
    write(tmp_path / ".auth/api-keys/aliases.json", {"stub": "loopback-only-key"})
    write(tmp_path / "config/agent-creation-defaults.local.json", {
        "provider_id": "test", "model": "second", "system_prompt": "DEFAULT_INSTRUCTIONS",
        "tools": ["file_read_tools", "user_interaction_tools"],
    })
    (tmp_path / "项目").mkdir()
    try:
        yield tmp_path, {"cwd": str(tmp_path / "项目"), "mcpServers": []}, seen, waiting
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(3)


@contextmanager
def launched(params, *args, cli=False):
    updates = []
    command = [sys.executable, "-m", "src.cli", "acp"] if cli else command_argv("agentpark")
    deadline = time.monotonic() + 25

    def check():
        return time.monotonic() > deadline

    cwd = str(Path(__file__).resolve().parents[1]) if cli else params["cwd"]
    client = AcpClient([*command, *args], cwd=cwd, env=os.environ.copy(), cancel_source=check,
                       on_update=lambda p: updates.append(p["update"]))
    try:
        yield client, updates
    finally:
        client.close()


def test_native_stdio_stream_resume_and_fork(workspace):
    root, params, seen, _ = workspace
    with launched(params, cli=True) as (client, updates):
        with pytest.raises(AcpRemoteError) as exc:
            client.request("session/new", params)
        assert exc.value.code == -32600
        caps = initialize(client)["agentCapabilities"]
        assert caps["loadSession"] and "resume" in caps["sessionCapabilities"]
        session = client.request("session/new", {
            **params, "systemPrompt": {"mode": "append", "content": [text("EXTRA_INSTRUCTIONS")]},
        })
        assert "agent" not in controls(session)
        sid = {"sessionId": session["sessionId"]}
        result = client.request("session/prompt", {**sid, "prompt": [text("第一轮")]})
        assert result["stopReason"] == "end_turn" and result["usage"]["totalTokens"] == 25
        assert [u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_message_chunk"] == ["你好", "✓"]
        assert seen[0]["model"] == "second"
        assert all(item in json.dumps(seen[0]) for item in ["DEFAULT_INSTRUCTIONS", "EXTRA_INSTRUCTIONS"])
        client.request("session/set_mode", {**sid, "modeId": "plan"})
        data = client.request("session/set_config_option", {**sid, "configId": "model", "value": "test/first"})
        assert controls(data)["mode"]["current"] == "plan"
        assert client.request("session/close", sid) == {}
        assert client.request("session/set_title", {**sid, "title": " 项目   甲 "}) == {"title": "项目 甲"}
        with pytest.raises(AcpRemoteError) as exc:
            client.request("session/prompt", {**sid, "prompt": [text("inactive")]})
        assert exc.value.code == -32002 and exc.value.data == sid

    write(root / "config/agent-creation-defaults.local.json", {
        "provider_id": "test", "model": "second", "system_prompt": "CHANGED_DEFAULTS",
    })
    with launched(params) as (client, updates):
        initialize(client)
        assert client.request("session/list", {"cwd": params["cwd"]})["sessions"][0]["title"] == "项目 甲"
        restored = client.request("session/resume", {"cwd": params["cwd"], **sid})
        assert controls(restored)["model"]["current"] == "test/first"
        assert not [u for u in updates if "content" in u]
        fork = client.request("session/fork", {"cwd": params["cwd"], **sid})
        assert fork["sessionId"] != sid["sessionId"]
        result = client.request("session/prompt", {"sessionId": fork["sessionId"], "prompt": [text("第二轮")]})
        assert result["stopReason"] == "end_turn" and seen[-1]["model"] == "first"
        history = json.dumps(seen[-1]["messages"], ensure_ascii=False)
        assert "DEFAULT_INSTRUCTIONS" in history
        assert "CHANGED_DEFAULTS" not in history and "EXTRA_INSTRUCTIONS" not in history
        assert all(item in history for item in ["第一轮", "你好✓", "第二轮"])
        updates.clear()
        client.request("session/load", {**params, **sid})
        assert "".join(u["content"]["text"] for u in updates if "content" in u) == "第一轮你好✓"
        assert client.request("session/delete", sid) == client.request("session/delete", sid) == {}
        assert len(client.request("session/list", {})["sessions"]) == 1
        with pytest.raises(AcpRemoteError) as exc:
            client.request("session/load", {**params, **sid})
        assert exc.value.code == -32002
    configs = [json.loads(path.read_text(encoding="utf-8"))
               for path in (root / "memories/.acp").glob("*/*/config.json")]
    assert {cfg["node_id"] for cfg in configs} == {"acp-" + item["sessionId"] for item in (sid, fork)}
    assert not list((root / "memories/default").glob("*/config.json"))
    assert "loopback-only-key" not in json.dumps(updates)


def test_standalone_agent_without_a_default_model(workspace):
    root, params, seen, _ = workspace
    write(root / "config/agent-creation-defaults.local.json", {})
    with launched(params) as (client, updates):
        initialize(client)
        result = client.request("session/new", params)
        fields = controls(result)
        assert "agent" not in fields and fields["model"]["current"] == "unbound"
        sid = {"sessionId": result["sessionId"]}
        for command in ("/help", "/status"):
            assert client.request("session/prompt", {**sid, "prompt": [text(command)]})["stopReason"] == "end_turn"
        assert "unbound" in updates[-1]["content"]["text"]
        with pytest.raises(AcpRemoteError, match="Select a chat model"):
            client.request("session/prompt", {**sid, "prompt": [text("needs model")]})
        assert not seen
        client.request("session/set_config_option", {**sid, "configId": "model", "value": "test/first"})
        client.request("session/prompt", {**sid, "prompt": [text("ready")]})
        assert len(seen) == 1 and seen[0]["model"] == "first"


def test_invalid_values_do_not_create_or_mutate_sessions(workspace):
    _, params, _, _ = workspace
    with launched(params) as (client, _):
        initialize(client)
        for bad in [{"cwd": "relative"}, {"mcpServers": [{}]}, {"systemPrompt": {"mode": "override"}},
                    {"systemPrompt": {"mode": "override", "content": [text(" ")]}},
                    {"systemPrompt": {"mode": "unsupported", "content": [text("instructions")]}},
                    {"additionalDirectories": ["relative"]}, {"additionalDirectories": params["cwd"]},
                    {"_meta": {"agentpark": {"selections": {"agent": "new"}}}},
                    {"_meta": {"agentpark": {"selections": {"agent": "node:other"}}}}]:
            with pytest.raises(AcpRemoteError) as exc:
                client.request("session/new", {**params, **bad})
            assert exc.value.code == -32602
        assert client.request("session/list", {}) == {"sessions": []}
        sid = {"sessionId": client.request("session/new", {**params, "_meta": None})["sessionId"]}
        for method, invalid in [("session/set_title", {"title": " "}),
                                ("session/set_config_option", {"configId": "agent", "value": "new"}),
                                ("session/set_config_option", {"configId": "model", "value": False}),
                                ("session/prompt", {"prompt": []}),
                                ("session/fork", {**params, "cursorId": "unknown"}),
                                ("session/resume", {**params, "cwd": str(Path(params["cwd"]).parent)})]:
            with pytest.raises(AcpRemoteError) as exc:
                client.request(method, {**sid, **invalid})
            assert exc.value.code == -32602
        assert client.request("session/close", {"sessionId": "../other"}) == {}
        assert client.request("session/prompt", {**sid, "prompt": [text("/status")]})["stopReason"] == "end_turn"


@pytest.mark.parametrize("responses", [False, True], ids=["chat", "responses"])
def test_session_roots_and_instruction_override(workspace, responses):
    root, params, seen, _ = workspace
    source = root / "config/agent-creation-defaults.local.json"
    original = {**json.loads(source.read_text(encoding="utf-8")), "instruction": "DEFAULT_ROLE"}
    write(source, original)
    provider_file = root / "config/modelProvider.json"
    catalog = json.loads(provider_file.read_text(encoding="utf-8"))
    catalog["providers"]["test"].update(responsesApi=responses,
                                        responsesReplayReasoningItems=False, defaultInstructionsText="MODEL_DEFAULTS")
    write(provider_file, catalog)
    extra = [root / "Z 资料", root / "A docs"]
    for directory in extra:
        directory.mkdir()
    paths = [str(directory) for directory in extra]
    with launched(params) as (client, _):
        caps = initialize(client)["agentCapabilities"]["sessionCapabilities"]
        assert caps["additionalDirectories"] == {} and caps["systemPrompt"]["mode"]["override"] == {}
        session = client.request("session/new", {
            **params, "additionalDirectories": paths,
            "systemPrompt": {"mode": "override", "content": [text("CLIENT_ROLE")]},
        })
        sid = {"sessionId": session["sessionId"]}
        assert client.request("session/list", {})["sessions"][0]["additionalDirectories"] == paths
        assert client.request("session/prompt", {**sid, "prompt": [text("Test")]})["stopReason"] == "end_turn"
        messages = seen[0]["input" if responses else "messages"]
        if responses:
            assert seen[0]["instructions"] == "CLIENT_ROLE"
        else:
            assert any(m["role"] == "system" and m["content"] == "CLIENT_ROLE" for m in messages)
        payload = json.dumps(seen[0], ensure_ascii=False)
        assert not any(v in payload for v in ["MODEL_DEFAULTS", "DEFAULT_ROLE", "DEFAULT_INSTRUCTIONS"])
        elements = "".join(f"<root>{p}</root>" for p in [params["cwd"], *paths])
        assert json.dumps(elements, ensure_ascii=False)[1:-1] in payload
        fork = client.request("session/fork", {**sid, **params, "additionalDirectories": paths[1:]})
        listed = {s["sessionId"]: s for s in client.request("session/list", {})["sessions"]}
        assert listed[fork["sessionId"]]["additionalDirectories"] == paths[1:]
        assert listed[sid["sessionId"]]["additionalDirectories"] == paths
        client.request("session/resume", {**params, **sid})
        assert client.request("session/prompt", {**sid, "prompt": [text("Again")]})["stopReason"] == "end_turn"
        restored = json.dumps(seen[1], ensure_ascii=False)
        assert all(v in restored for v in ["DEFAULT_ROLE", "DEFAULT_INSTRUCTIONS"])
        assert "CLIENT_ROLE" not in restored and "Z 资料" not in restored
    assert json.loads(source.read_text(encoding="utf-8")) == original


def test_inflight_cancellation_and_parallel_session(workspace):
    _, params, seen, waiting = workspace
    with launched(params) as (client, updates):
        initialize(client)
        first, second = [client.request("session/new", params)["sessionId"] for _ in range(2)]
        results = []
        dispatched = False

        def poll():
            nonlocal dispatched
            if not dispatched and waiting.is_set():
                dispatched = True
                client.start_side_request("session/prompt", {"sessionId": second, "prompt": [text("/help")]}, results.append)
                client.start_side_request("_session/steering", {"sessionId": first, "prompt": [text("more")]}, results.append)
                client.notify("session/cancel", {"sessionId": first})

        result = client.request("session/prompt", {"sessionId": first, "prompt": [text("WAIT_HERE")]}, on_poll=poll)
        assert result == {"stopReason": "cancelled"}
        assert len(seen) == 1 and {"stopReason": "end_turn"} in results and {"outcome": "promptRequired"} in results
        assert any("/status" in u["content"]["text"] for u in updates if "content" in u)


def test_canvas_target_native_turn(workspace):
    root, params, seen, _ = workspace
    node = root / "memories/default/canvas"
    path = node / "config.json"
    write(path, {"type_id": "acp_agent_node", "node_id": "canvas", "working_path": params["cwd"],
                 "instruction": "CANVAS_INSTRUCTION",
                 "acp_config": {"target": "agentpark", "selections": {}}})
    context = HarnessContext(str(path), str(node), {"access_role": "developer"})
    processes = HarnessProcesses()
    try:
        status = processes.execute("acp_agent", context, "/status")
        assert "AgentPark Agent" in status.text and "second" in status.text and not seen
        result = processes.execute("acp_agent", context, "测试中文")
        assert seen[0]["model"] == "second"
        assert "CANVAS_INSTRUCTION" in json.dumps(seen[0]["messages"])
        assert "CANVAS_INSTRUCTION" not in json.dumps(seen[0]["messages"][-1])
        assert result.text == "你好✓"
    finally:
        processes.close_all()


@pytest.mark.parametrize(("prompt", "decision", "expected"), [
    ("ASK_FORM", "green", "green"),
    ("READ_BUFFER", "allow_once", "EDITOR_BUFFER"),
    ("READ_BUFFER", "reject_once", "permission_denied"),
])
def test_canvas_reverse_calls(workspace, prompt, decision, expected):
    root, params, seen, _ = workspace
    node = root / "memories/default/canvas"
    path = node / "config.json"
    write(path, {"type_id": "acp_agent_node", "node_id": "canvas", "working_path": params["cwd"],
                 "acp_config": {"target": "agentpark", "selections": {}}})
    (Path(params["cwd"]) / "test.txt").write_text("EDITOR_BUFFER", encoding="utf-8")
    notices = []

    def respond(event):
        if event.get("stage") != "user_interaction_created":
            return
        rid = json.loads(event["message"])["request_id"]
        schema = read_interaction_request(rid)["schema"]
        notices.append(schema["kind"])
        field = schema["fields"][0]
        assert decision in [o["value"] for o in field["options"]]
        submit_interaction_response(rid, {"values": {field["id"]: decision}})

    context = HarnessContext(str(path), str(node), {"access_role": "developer", "stream_callback": respond})
    processes = HarnessProcesses()
    try:
        result = processes.execute("acp_agent", context, prompt)
        assert result.text == "你好✓"
        assert notices == ["acp_question" if prompt == "ASK_FORM" else "acp_permission"]
        assert len(seen) == 2 and expected in json.dumps(seen[-1]["messages"])
        if decision == "reject_once":
            assert "EDITOR_BUFFER" not in json.dumps(seen[-1])
    finally:
        processes.close_all()
