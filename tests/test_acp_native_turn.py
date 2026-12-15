"""Exercise the real Agent node over a mock provider, including native storage and tools."""
import base64
from concurrent.futures import CancelledError
import json
from pathlib import Path
import sys
from threading import Barrier

import pytest

from nodes import agent_node
from src.acp_agent.content import user_message
from src.acp_agent.events import TurnEvents, usage_from_sidecars
from src.acp_agent.interaction import ClientInteraction
from src.acp_agent.mcp import parse_servers
from src.acp_agent.turn import run_turn, validate_mcp_servers, validate_prompt
from src.providers.openai_responses_runtime import OpenAIResponsesRuntime
from src.providers.responses_stream_events import ResponsesFunctionCallStreamItem, ResponsesOutputItemDone
from src.runtime_cancellation import CancellationSignal
from src.user_interaction_schema import normalize_interaction_schema


def text(value):
    return {"type": "text", "text": value}


@pytest.fixture
def native(tmp_path, monkeypatch):
    config = {"type": "openai", "supportmode": ["chat"], "model": "gpt-test",
              "baseUrl": "https://provider.test/v1", "apiKey": "test", "responsesApi": True,
              "toolResultSubmissionMaxChars": 24000}
    monkeypatch.setattr(agent_node.ConfigLoader, "get_provider_config", lambda *_: dict(config))
    monkeypatch.setattr(agent_node.ConfigLoader, "get_workspace_config", lambda self: {})
    (tmp_path / "config.json").write_text(json.dumps({
        "provider_id": "test-provider", "working_path": str(tmp_path),
        "system_prompt": "Original system prompt.\n\nACP appended message.",
    }), encoding="utf-8")
    updates = []
    payloads = []
    responses = []

    def provider(_self, *, payload_json, item_event_handler, **_kwargs):
        payloads.append(json.loads(payload_json))
        result = responses.pop(0)
        for i, item in enumerate(result["output"]):
            if item["type"] == "function_call" and item_event_handler is not None:
                call = ResponsesFunctionCallStreamItem(**{k: v for k, v in item.items() if k != "type"})
                item_event_handler(ResponsesOutputItemDone(item["id"], i, item["type"], item, call))
        return result

    monkeypatch.setattr(OpenAIResponsesRuntime, "_send_responses_request", provider)
    params = dict(directory=tmp_path, graph_id="test", node_id="native", session_id="sid",
                  cwd=str(tmp_path), prompt=[text("你好")], mcp_servers=[], emit=updates.append,
                  request=lambda *_: pytest.fail("unexpected client request"),
                  cancelled=CancellationSignal(), client_capabilities={})
    return params, updates, payloads, responses


def answer(value):
    return {"id": "resp-done", "output": [{"type": "message", "content": [
        {"type": "output_text", "text": value}]}],
        "usage": {"input_tokens": 2, "output_tokens": 3, "total_tokens": 5}}


def tool(name, **kwargs):
    return {"id": "resp-tool", "output": [{
        "type": "function_call", "id": "fc-1", "call_id": "call-1", "status": "completed",
        "name": name, "arguments": json.dumps(kwargs),
    }]}


def test_native_turn_history_and_usage(native, tmp_path):
    params, updates, payloads, responses = native
    responses.extend([answer("第一条"), answer("第二条")])
    first = run_turn(**params)
    assert first == {"stopReason": "end_turn", "usage": {"inputTokens": 2, "outputTokens": 3, "totalTokens": 5}}
    assert [item["content"]["text"] for item in updates] == ["第一条"]
    params["prompt"] = [text("继续")]
    assert run_turn(**params)["stopReason"] == "end_turn"
    messages = [(item["role"], piece["text"]) for item in payloads[-1]["input"] if "role" in item
                for piece in item["content"] if "text" in piece]
    assert messages[-3:] == [("user", "你好"), ("assistant", "第一条"), ("user", "继续")]
    assert messages.count(("user", "继续")) == 1
    for payload in payloads:
        assert json.dumps(payload).count("ACP appended message.") == 1
    records = [json.loads(line) for line in (tmp_path / "messages.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [item["role"] for item in records if item["role"] != "metadata"] == ["user", "assistant"] * 2


@pytest.mark.parametrize("allowed", [True, False])
def test_permission_controls_native_mcp_dispatch_and_steering(native, monkeypatch, allowed, tmp_path):
    import nodes.agent_mcp_runtime as runtime

    params, updates, payloads, responses = native
    calls = []

    class Client:
        def __init__(self, server):
            assert server.config["headers"] == {"Test": "ephemeral"}
        def list_tools(self):
            return [{"name": "echo", "inputSchema": {"type": "object"}}]
        def call_tool(self, name, arguments):
            calls.append((name, arguments))
            return "completed"

    def request(method, data):
        assert method == "session/request_permission"
        assert data["toolCall"]["toolCallId"] == "call-1"
        assert data["toolCall"]["rawInput"] == {"msg": "hello"}
        assert updates[-1]["status"] == "pending"
        return {"outcome": {"outcome": "selected", "optionId": "allow_once" if allowed else "reject_once"}}

    monkeypatch.setattr(runtime, "McpServerClient", Client)
    params["mcp_servers"] = [{"type": "http", "name": "demo", "url": "https://example.test/mcp",
                             "headers": [{"name": "Test", "value": "ephemeral"}]}]
    responses.extend([tool("mcp__demo__echo", msg="hello"), answer("Done")])
    params["request"] = request
    pending = [[text("第二条指令")]]
    params["consume_steering"] = lambda: [pending.pop()] if pending else []
    assert run_turn(**params)["stopReason"] == "end_turn"
    assert calls == ([("echo", {"msg": "hello"})] if allowed else [])
    assert [u["status"] for u in updates if "status" in u] == (
        ["pending", "in_progress", "completed"] if allowed else ["pending", "failed"])
    assert [u["content"] for u in updates if u["sessionUpdate"] == "user_message_chunk"] == [text("第二条指令")]
    assert "第二条指令" in json.dumps(payloads[-1]["input"], ensure_ascii=False)
    assert "ephemeral" not in (tmp_path / "config.json").read_text(encoding="utf-8")
    if not allowed:
        assert "permission_denied" in json.dumps(payloads[-1])


def test_cancelled_turn_is_not_admitted(native, tmp_path):
    params, updates, payloads, _ = native
    params["cancelled"].set()
    assert run_turn(**params) == {"stopReason": "cancelled"}
    assert not updates and not payloads and not (tmp_path / "messages.jsonl").exists()


def test_cancellation_during_permission_closes_tool_without_dispatch(native):
    params, updates, payloads, responses = native
    responses.append(tool("activate_skill", skill="user-interaction"))

    def request(method, data):
        assert method == "session/request_permission"
        params["cancelled"].set()
        raise CancelledError()

    params["request"] = request
    assert run_turn(**params) == {"stopReason": "cancelled"}
    assert len(payloads) == 1
    assert [item["status"] for item in updates] == ["pending", "failed"]


def test_parallel_tools_have_individual_permissions(native):
    params, updates, payloads, responses = native
    calls = tool("activate_skill", skill="user-interaction")
    calls["output"].append({**tool("activate_skill", skill="node-memory")["output"][0],
                            "id": "fc-2", "call_id": "call-2"})
    responses.extend([calls, answer("Done")])
    barrier = Barrier(2, timeout=5)

    def request(method, data):
        assert method == "session/request_permission"
        barrier.wait()
        allowed = data["toolCall"]["toolCallId"] == "call-1"
        return {"outcome": {"outcome": "selected", "optionId": "allow_once" if allowed else "reject_once"}}

    params["request"] = request
    assert run_turn(**params)["stopReason"] == "end_turn"
    assert [u["status"] for u in updates if u.get("toolCallId") == "call-1"] == ["pending", "in_progress", "completed"]
    assert [u["status"] for u in updates if u.get("toolCallId") == "call-2"] == ["pending", "failed"]
    assert "permission_denied" in json.dumps(payloads[-1])


def test_ask_user_reaches_eligible_acp_client_and_provider(native, tmp_path):
    params, updates, payloads, responses = native
    (tmp_path / "config.json").write_text(json.dumps({
        "provider_id": "test-provider", "tools": ["user_interaction_tools"],
    }), encoding="utf-8")
    params["client_capabilities"] = {"elicitation": {"form": {}}}
    responses.extend([tool("ask_user", title="Feedback", questions=[{"question": "Answer?"}]), answer("Done")])

    def request(method, data):
        assert method == "elicitation/create"
        assert data["requestedSchema"]["required"] == ["q_1"]
        return {"action": "accept", "content": {"q_1": "my-answer"}}

    params["request"] = request
    assert run_turn(**params)["stopReason"] == "end_turn"
    assert "my-answer" in json.dumps(payloads[-1])
    assert [u["status"] for u in updates if "status" in u] == ["pending", "in_progress", "completed"]


def test_client_tools_require_corresponding_native_tools(native):
    params, _updates, payloads, responses = native
    params.update(client_capabilities={"terminal": True, "fs": {"readTextFile": True, "writeTextFile": True}},
                  cleanup=lambda *_: pytest.fail("unexpected terminal resource"))
    responses.append(answer("Done"))
    run_turn(**params)
    assert not any(t.get("name", "").startswith("acp_") for t in payloads[0]["tools"])


def test_client_file_tools_preserve_editor_buffer(native, tmp_path):
    params, _updates, payloads, responses = native
    (tmp_path / "config.json").write_text(json.dumps({
        "provider_id": "test-provider", "tools": ["file_read_tools", "file_write_tools"],
    }), encoding="utf-8")
    file = tmp_path / "demo.py"
    file.write_text("disk", encoding="utf-8")
    operations = []

    def request(method, data):
        operations.append(method)
        assert data["sessionId"] == "sid"
        if method == "session/request_permission":
            return {"outcome": {"outcome": "selected", "optionId": "allow_once"}}
        assert data["path"] == str(file.resolve())
        if method == "fs/read_text_file":
            assert data["line"] == 2 and data["limit"] == 4
            return {"content": "editor-unsaved"}
        assert method == "fs/write_text_file" and data["content"] == "updated"
        return {}

    params.update(request=request, client_capabilities={"fs": {"readTextFile": True, "writeTextFile": True}})
    read = tool("acp_read_text_file", path="demo.py", line=2, limit=4)
    write = tool("acp_write_text_file", path="demo.py", content="updated")
    write["output"][0].update(id="fc-2", call_id="call-2")
    responses.extend([read, write, answer("Done")])
    assert run_turn(**params)["stopReason"] == "end_turn"
    assert operations == ["session/request_permission", "fs/read_text_file", "session/request_permission",
                          "fs/write_text_file"]
    assert "editor-unsaved" in json.dumps(payloads[1]["input"])
    assert file.read_text(encoding="utf-8") == "disk"


@pytest.mark.parametrize("cancel", [True, False])
def test_client_terminal_lifetime(native, tmp_path, cancel):
    params, updates, payloads, responses = native
    (tmp_path / "config.json").write_text(json.dumps({
        "provider_id": "test-provider", "tools": ["console_tools"],
    }), encoding="utf-8")
    operations = []

    def request(method, data):
        operations.append(method)
        assert data["sessionId"] == "sid"
        if method == "session/request_permission":
            return {"outcome": {"outcome": "selected", "optionId": "allow_once"}}
        if method == "terminal/create":
            assert data["command"] == sys.executable and data["args"] == ["--version"]
            return {"terminalId": "tid"}
        assert data["terminalId"] == "tid"
        if method == "terminal/output":
            if cancel:
                params["cancelled"].set()
                raise CancelledError()
            return {"output": "python-version", "truncated": False, "exitStatus": {"exitCode": 0}}
        assert method == "terminal/wait_for_exit"
        return {"exitCode": 0}

    def cleanup(method, data):
        assert data == {"sessionId": "sid", "terminalId": "tid"}
        operations.append(method)
        return {}

    params.update(request=request, client_capabilities={"terminal": True}, cleanup=cleanup)
    responses.extend([tool("acp_run_terminal", command=sys.executable, args=["--version"]), answer("Done")])
    result = run_turn(**params)
    assert operations[:3] == ["session/request_permission", "terminal/create", "terminal/output"]
    assert [u for u in updates if u.get("content") == [{"type": "terminal", "terminalId": "tid"}]]
    if cancel:
        assert result == {"stopReason": "cancelled"}
        assert operations[3:] == ["terminal/kill", "terminal/release"]
    else:
        assert result["stopReason"] == "end_turn"
        assert operations[3:] == ["terminal/wait_for_exit", "terminal/output", "terminal/release"]
        assert "python-version" in json.dumps(payloads[-1]["input"])


def test_elicitation_capability_and_answer_validation():
    form = normalize_interaction_schema(title="Choose", fields=[{
        "id": "mode", "label": "Mode", "type": "select", "required": True,
        "options": [{"value": "fast", "label": "Fast"}],
    }])
    def request(method, data):
        assert method == "elicitation/create" and data["mode"] == "form" and data["sessionId"] == "sid"
        fields = data["requestedSchema"]["properties"]
        assert fields["mode"]["oneOf"] == [{"const": "fast", "title": "Fast"}]
        return {"action": "accept", "content": {"mode": "fast"}}

    with pytest.raises(ValueError, match="does not support"):
        ClientInteraction("sid", {}, request).interact(form)
    caps = {"elicitation": {"form": {}}}
    assert ClientInteraction("sid", caps, request).interact(form)["response"]["values"] == {"mode": "fast"}
    with pytest.raises(ValueError):
        ClientInteraction("sid", caps, lambda *_: {"action": "accept", "content": {"mode": "bad"}}).interact(form)


def test_content_blocks_and_validation(tmp_path):
    data = base64.b64encode(b"binary-content").decode()
    blocks = [text("content"), {"type": "resource", "resource": {"uri": "file:///doc", "text": "embedded"}},
              {"type": "resource_link", "uri": "file:///image.png", "name": "pic"},
              {"type": "image", "mimeType": "image/png", "data": data},
              {"type": "audio", "mimeType": "audio/mpeg", "data": data}]
    validate_prompt(blocks)
    parts = user_message(blocks, tmp_path)["parts"]
    assert parts[:3] == [text("content"), text("[file:///doc]\nembedded"), text("[pic] file:///image.png")]
    assert [part["resource"]["kind"] for part in parts[3:]] == ["image", "audio"]
    assert all(Path(part["resource"]["uri"]).read_bytes() == b"binary-content" for part in parts[3:])
    for prompt in ([], [{}], [text(1)], [{"type": "image", "mimeType": "image/png", "data": "invalid"}],
                   [{"type": "resource", "resource": {"uri": "a", "blob": "YQ==", "text": "x"}}]):
        with pytest.raises(ValueError):
            validate_prompt(prompt)


def test_mcp_server_validation(tmp_path):
    servers = [{"name": "test", "command": sys.executable, "args": ["-V"], "env": []},
               {"type": "sse", "name": "other", "url": "https://example.test/sse", "headers": []}]
    validate_mcp_servers(servers)
    parsed = parse_servers(servers, str(tmp_path))
    assert parsed["test"]["cwd"] == str(tmp_path)
    assert parsed["other"]["transport"] == "sse"
    for bad in ([{}], [*servers, servers[0]], [{**servers[0], "env": {}}], [{**servers[1], "url": "bad"}]):
        with pytest.raises(ValueError):
            validate_mcp_servers(bad)


def test_event_stream_boundaries_and_plans():
    updates = []
    events = TurnEvents(updates.append, lambda _event: None)
    events.handle({"type": "node_thinking_delta", "delta": "thinking"})
    events.handle({"type": "plan_update", "entries": [{"content": "work", "status": "pending", "priority": "low"}]})
    events.handle({"type": "node_message_delta", "delta": "abc"})
    events.handle({"type": "node_assistant_message_committed", "text": "abc"})
    events.handle({"type": "node_message_delta", "delta": "de"})
    events.finish({"parts": [text("def")]})
    assert [item["sessionUpdate"] for item in updates] == [
        "agent_thought_chunk", "plan", "agent_message_chunk", "agent_message_chunk", "agent_message_chunk"]
    assert updates[2]["messageId"] != updates[3]["messageId"] == updates[4]["messageId"]
    assert "".join(item["content"]["text"] for item in updates[2:]) == "abcdef"


def test_incomplete_usage_stays_in_native_metadata():
    totals = {"actual_input_tokens": 7, "actual_output_tokens": 10}
    metadata = {"scope": "agent_run", "provider_requests": {"totals": totals}}
    sidecars = [{"parts": [{"type": "structured", "data": metadata}]}]
    assert usage_from_sidecars(sidecars) == {}
    totals["actual_total_tokens"] = 17
    assert usage_from_sidecars(sidecars) == {"inputTokens": 7, "outputTokens": 10, "totalTokens": 17}
