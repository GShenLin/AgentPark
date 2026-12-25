"""Regression and integration tests for MCP inline image extraction and persistent stdio MCP sessions."""
from __future__ import annotations

import base64
from io import BytesIO
import json
import os
import sys
import time
from types import SimpleNamespace

from PIL import Image
import pytest

from nodes.agent_mcp_loader import McpServerLoadError, register_mcp_server_tools
from src.mcp.stdio_session_pool import close_all_stdio_mcp_sessions, get_stdio_mcp_session_pool
from src.node_storage.memory.writer import append_node_memory_entry, append_node_tool_call_entry
from src.node_storage.node_memory_conversation import read_conversation
from src.node_storage.runtime_event_store import normalize_runtime_event
from src.providers.responses_followup import build_responses_followup_result
from src.tool.base_tool import BaseTool
from src.tool.tool_call_protocol import from_openai_tool_call


def _large_jpeg_b64() -> str:
    img = Image.new("RGB", (640, 360))
    px = img.load()
    for y in range(360):
        for x in range(640):
            px[x, y] = ((x * 37 + y * 17) % 256, (x * 13 ^ y * 29) % 256, (x * 7 + y * 53) % 256)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=85)
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    assert len(encoded) > 60000
    return encoded


def _make_agent(tmp_path):
    memory_dir = tmp_path / "memories" / "default" / "Agent1"
    memory_dir.mkdir(parents=True, exist_ok=True)
    memory_path = str(memory_dir / "memory.md")
    messages_path = str(memory_dir / "messages.jsonl")
    events: list[dict] = []

    def on_event(event: dict):
        events.append(event)
        if event.get("type") == "tool_call_end":
            append_node_tool_call_entry(memory_path, messages_path, normalize_runtime_event(event))

    agent = SimpleNamespace(
        config={"working_path": str(tmp_path), "model": "vision-test", "responsesApi": True},
        current_memory_path=memory_path,
        tool_event_callback=on_event,
        messages=[],
    )
    agent.tools = BaseTool(agent)
    agent.Message = lambda role, content, **kwargs: agent.messages.append({"role": role, "content": content, **kwargs})
    agent.RuntimeInstruction = lambda text, **kwargs: agent.messages.append({"role": "developer", "content": text, **kwargs})
    agent._responses_tool_output = lambda ex: ex.cleaned_result
    agent._build_non_retryable_tool_warning = lambda _name, _res: ""
    agent._validate_responses_followup_call_id = lambda _cid: None
    return agent, memory_path, messages_path, events


def _write_stateful_image_stdio_server(path) -> None:
    path.write_text(
        r'''
import base64, io, json, os, sys
from PIL import Image

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")

def _make_jpeg_b64():
    img = Image.new("RGB", (640, 360))
    px = img.load()
    for y in range(360):
        for x in range(640):
            px[x, y] = ((x * 37 + y * 17) % 256, (x * 13 ^ y * 29) % 256, (x * 7 + y * 53) % 256)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode("ascii")

LARGE_B64 = _make_jpeg_b64()
STATE = {}
PID = os.getpid()
TOOLS = [
    {"name": "shot", "description": "Capture", "inputSchema": {"type": "object", "properties": {"extra_chars": {"type": "integer"}}}},
    {"name": "set_val", "description": "Set", "inputSchema": {"type": "object", "properties": {"k": {"type": "string"}, "v": {"type": "string"}}}},
    {"name": "get_val", "description": "Get", "inputSchema": {"type": "object", "properties": {"k": {"type": "string"}}}},
    {"name": "crash_now", "description": "Exit process", "inputSchema": {"type": "object", "properties": {}}},
]

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    req_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        resp = {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "img-state", "version": "1.0"}}}
    elif req_id is None:
        continue
    elif method == "tools/list":
        resp = {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "shot":
            extra = "x" * int(args.get("extra_chars") or 0)
            meta = {"window": {"id": 9, "title": "MF [调试游戏]"}, "observation_id": "obs-9", "width": 640, "height": 360}
            if extra:
                meta["extra"] = extra
            res = {"content": [{"type": "text", "text": json.dumps(meta, ensure_ascii=False)}, {"type": "image", "mimeType": "image/jpeg", "data": LARGE_B64}], "isError": False}
        elif name == "set_val":
            STATE[args["k"]] = args["v"]
            res = {"content": [{"type": "text", "text": json.dumps({"pid": PID, "ok": True})}], "isError": False}
        elif name == "get_val":
            res = {"content": [{"type": "text", "text": json.dumps({"pid": PID, "v": STATE.get(args["k"])})}], "isError": False}
        elif name == "crash_now":
            os._exit(2)
        else:
            res = {"content": [{"type": "text", "text": "unknown"}], "isError": True}
        resp = {"jsonrpc": "2.0", "id": req_id, "result": res}
    else:
        resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "not found"}}
    sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
    sys.stdout.flush()
''',
        encoding="utf-8",
    )


def test_mcp_inline_image_bypasses_text_cap_materializes_and_reaches_responses_input(tmp_path):
    script = tmp_path / "mcp_img_server.py"
    _write_stateful_image_stdio_server(script)
    agent, memory_path, messages_path, events = _make_agent(tmp_path)
    append_node_memory_entry(memory_path, messages_path, "user", "截图看看")

    settings = {
        "mcpServers": {
            "img-mcp": {
                "transport": "stdio",
                "command": sys.executable,
                "args": [str(script)],
                "toolResultMaxChars": 2000,
                "readTimeoutSeconds": 10,
            }
        }
    }
    try:
        register_mcp_server_tools(agent, ["img-mcp"], settings=settings)

        # 1. >60KB inline JPEG with compact metadata must NOT be truncated; image is extracted & persisted.
        exec_ok = agent.tools.execute_tool_call(from_openai_tool_call({
            "id": "call-img-1",
            "function": {"name": "mcp__img-mcp__shot", "arguments": "{}"},
        }))
        assert exec_ok.status == "completed"
        cleaned = json.loads(exec_ok.cleaned_result)
        assert cleaned.get("status") != "mcp_tool_result_truncated"
        assert cleaned["content"][1]["data"] == "<base64_image_data_truncated>"
        saved_path = cleaned["content"][1]["image_path"]
        assert saved_path and os.path.isfile(saved_path) and saved_path.endswith(".jpg")
        assert len(exec_ok.images) == 1
        assert exec_ok.images[0]["source_kind"] == "mcp_image"
        assert exec_ok.images[0]["desktop_frame"] == "state"
        assert len(exec_ok.images[0]["base64"]) > 60000

        # Conversation history receives a visible tool_image card.
        append_node_memory_entry(memory_path, messages_path, "assistant", "已看到截图。")
        conversation = read_conversation(memory_path, messages_path, running=False)
        img_cards = [m for m in conversation if m["id"] == "tool-image-call-img-1"]
        assert len(img_cards) == 1
        assert img_cards[0]["parts"][1]["resource"]["uri"] == saved_path

        # Responses API followup carries compact function_call_output text + real input_image item.
        record = build_responses_followup_result(agent, [exec_ok])
        fn_out = next(item for item in record.followup_items if item.get("type") == "function_call_output")
        assert len(fn_out["output"]) < 1000
        assert "/9j/" not in fn_out["output"]
        assert len(record.image_items) == 1
        assert record.image_items[0]["content"][1]["type"] == "input_image"
        assert record.image_items[0]["content"][1]["image_url"].startswith("data:image/jpeg;base64,")

        # 2. Oversized TEXT payload (even with an image) MUST still trigger mcp_tool_result_truncated.
        exec_big_text = agent.tools.execute_tool_call(from_openai_tool_call({
            "id": "call-img-big-text",
            "function": {"name": "mcp__img-mcp__shot", "arguments": json.dumps({"extra_chars": 5000})},
        }))
        big_payload = json.loads(exec_big_text.cleaned_result)
        assert big_payload["status"] == "mcp_tool_result_truncated"
        assert big_payload["result_chars_limit"] == 2000
        assert exec_big_text.images == ()
    finally:
        close_all_stdio_mcp_sessions()


def test_stdio_mcp_pool_persists_state_recovers_from_crash_and_evicts_on_idle(tmp_path):
    script = tmp_path / "mcp_state_server.py"
    _write_stateful_image_stdio_server(script)
    agent, _, _, _ = _make_agent(tmp_path)
    settings = {
        "mcpServers": {
            "state-mcp": {
                "transport": "stdio",
                "command": sys.executable,
                "args": [str(script)],
                "sessionIdleTimeoutSeconds": 0.4,
                "readTimeoutSeconds": 10,
            }
        }
    }
    try:
        register_mcp_server_tools(agent, ["state-mcp"], settings=settings)

        r1 = agent.tools.execute_tool_result("mcp__state-mcp__set_val", {"k": "bag", "v": "sword"})
        r2 = agent.tools.execute_tool_result("mcp__state-mcp__get_val", {"k": "bag"})
        d1 = json.loads(json.loads(r1.result)["content"][0]["text"])
        d2 = json.loads(json.loads(r2.result)["content"][0]["text"])
        assert d1["pid"] == d2["pid"]
        assert d2["v"] == "sword"

        # Crash the subprocess; the failing call reports an error, and the next call auto-recovers on a fresh PID.
        crashed = agent.tools.execute_tool_result("mcp__state-mcp__crash_now", {})
        assert not crashed.ok
        r3 = agent.tools.execute_tool_result("mcp__state-mcp__get_val", {"k": "bag"})
        assert r3.ok
        d3 = json.loads(json.loads(r3.result)["content"][0]["text"])
        assert d3["pid"] != d1["pid"]
        assert d3["v"] is None

        # Idle timeout automatically closes the session and removes it from the pool.
        time.sleep(0.8)
        assert get_stdio_mcp_session_pool().active_count() == 0
    finally:
        close_all_stdio_mcp_sessions()


def test_persistent_session_option_validation_and_disable(tmp_path):
    script = tmp_path / "mcp_once_server.py"
    _write_stateful_image_stdio_server(script)
    agent, _, _, _ = _make_agent(tmp_path)

    bad_settings = {
        "mcpServers": {
            "bad-mcp": {
                "transport": "stdio",
                "command": sys.executable,
                "args": [str(script)],
                "persistentSession": "yes",
            }
        }
    }
    with pytest.raises(McpServerLoadError, match="persistentSession must be a boolean"):
        register_mcp_server_tools(agent, ["bad-mcp"], settings=bad_settings)

    ephemeral_settings = {
        "mcpServers": {
            "ephemeral-mcp": {
                "transport": "stdio",
                "command": sys.executable,
                "args": [str(script)],
                "persistentSession": False,
                "readTimeoutSeconds": 10,
            }
        }
    }
    register_mcp_server_tools(agent, ["ephemeral-mcp"], settings=ephemeral_settings)
    r1 = agent.tools.execute_tool_result("mcp__ephemeral-mcp__set_val", {"k": "a", "v": "1"})
    r2 = agent.tools.execute_tool_result("mcp__ephemeral-mcp__get_val", {"k": "a"})
    d1 = json.loads(json.loads(r1.result)["content"][0]["text"])
    d2 = json.loads(json.loads(r2.result)["content"][0]["text"])
    assert d1["pid"] != d2["pid"]
    assert d2["v"] is None
