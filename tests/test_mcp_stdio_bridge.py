from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from src.mcp.bridge_endpoint import (
    clear_local_mcp_endpoint,
    register_local_mcp_endpoint,
    resolve_local_mcp_endpoint,
)
from src.mcp.harness_bridge import (
    build_acp_agentpark_mcp_server,
    build_acp_remote_workspace_mcp_server,
    build_stdio_agentpark_mcp_dict,
    sync_workspace_mcp_config,
)
from src.mcp.stdio_bridge import StdioMcpBridge
from src.providers.curl_types import CurlResponse


def test_bridge_endpoint_registry_priority(monkeypatch):
    clear_local_mcp_endpoint()
    monkeypatch.delenv("AGENTPARK_MCP_URL", raising=False)
    monkeypatch.setenv("AGENTPARK_SERVER_PORT", "9123")
    assert resolve_local_mcp_endpoint() == "http://127.0.0.1:9123/mcp"
    monkeypatch.setenv("AGENTPARK_MCP_URL", "http://127.0.0.1:9555/mcp/")
    assert resolve_local_mcp_endpoint() == "http://127.0.0.1:9555/mcp"
    register_local_mcp_endpoint("http://127.0.0.1:8766/mcp/")
    assert resolve_local_mcp_endpoint() == "http://127.0.0.1:8766/mcp"
    clear_local_mcp_endpoint()


def test_stdio_bridge_forwards_json_sse_and_caller_headers(monkeypatch):
    captured = []

    def fake_request(self, *, url, method="GET", headers=None, body=None, timeout_sec=180.0, **kwargs):
        captured.append((url, method, dict(headers or {}), body.decode("utf-8") if body else ""))
        req = json.loads(body.decode("utf-8"))
        if req["method"] == "initialize":
            return CurlResponse(
                json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": "2025-03-26"}}),
                200,
                headers={"content-type": "application/json", "mcp-session-id": "sess-xyz"},
            )
        if req["method"] == "notifications/initialized":
            return CurlResponse("", 202)
        sse_body = 'event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"tools":[]}}\n\n'
        return CurlResponse(
            sse_body,
            200,
            headers={"content-type": "text/event-stream"},
        )

    monkeypatch.setattr("src.mcp.stdio_bridge.CurlHttpTransport.request", fake_request)

    bridge = StdioMcpBridge(endpoint="http://127.0.0.1:8766/mcp", graph_id="图谱A", node_id="节点1")
    stdin = io.StringIO(
        '{"jsonrpc":"2.0","id":1,"method":"initialize"}\n'
        '{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
        '{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n'
    )
    stdout = io.StringIO()
    assert bridge.serve(stdin=stdin, stdout=stdout) == 0

    lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert len(lines) == 2
    assert lines[0]["id"] == 1
    assert lines[1]["result"] == {"tools": []}
    assert captured[0][0] == "http://127.0.0.1:8766/mcp/"
    assert captured[0][2]["x-agentpark-graph-id"].startswith("utf8b64:")
    assert captured[2][2]["mcp-session-id"] == "sess-xyz"


def test_acp_and_workspace_mcp_bridge_helpers(tmp_path):
    acp_entry = build_acp_agentpark_mcp_server("g-main", "node-9", server_url="http://127.0.0.1:8766/mcp")
    assert acp_entry["name"] == "agentpark"
    assert acp_entry["args"] == ["-m", "src.mcp.stdio_bridge"]
    env_map = {item["name"]: item["value"] for item in acp_entry["env"]}
    assert env_map["PYTHONUTF8"] == "1"
    assert env_map["PYTHONIOENCODING"] == "utf-8"

    stdio_entry = build_stdio_agentpark_mcp_dict("g-main", "node-9", server_url="http://127.0.0.1:8766/mcp")
    assert stdio_entry["env"]["PYTHONUTF8"] == "1"
    assert stdio_entry["env"]["PYTHONIOENCODING"] == "utf-8"

    remote_entry = build_acp_remote_workspace_mcp_server("worker-1", "/work")
    remote_env = {item["name"]: item["value"] for item in remote_entry["env"]}
    assert remote_env["PYTHONUTF8"] == "1"
    assert remote_env["PYTHONIOENCODING"] == "utf-8"

    path = sync_workspace_mcp_config(
        str(tmp_path),
        enabled=True,
        graph_id="g-main",
        node_id="node-9",
        server_url="http://127.0.0.1:8766/mcp",
    )
    assert path == tmp_path / ".agents" / "mcp_config.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["mcpServers"]["agentpark"]["serverUrl"] == "http://127.0.0.1:8766/mcp"


def test_stdio_bridge_subprocess_handles_utf8_cjk_without_pythonutf8_env():
    """Subprocess stdin/stdout must stay strictly UTF-8 on Windows even without PYTHONUTF8."""
    received_bodies: list[dict] = []
    cjk_message = (
        "用户指定我做持续只读监督。r125 画面已落盘时学习记录 latest=124，"
        "建议按已结算轮次对齐帧与动作，打游戏组员反馈不应出现编码损坏。"
    )

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8"))
            received_bodies.append(parsed)
            reply = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": parsed["id"],
                    "result": {"content": [{"type": "text", "text": f"回执：{cjk_message}"}]},
                },
                ensure_ascii=False,
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, format, *args):
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
        env["AGENTPARK_MCP_URL"] = f"http://127.0.0.1:{server.server_address[1]}/mcp/"
        req = {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "askGroupLeader", "arguments": {"message": cjk_message, "pause_for_reply": False}},
        }
        payload = (json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8")
        proc = subprocess.run(
            [sys.executable, "-m", "src.mcp.stdio_bridge"],
            input=payload,
            capture_output=True,
            env=env,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
        assert b"\r\n" not in proc.stdout
        reply = json.loads(proc.stdout.decode("utf-8"))
        assert reply["id"] == 7
        assert reply["result"]["content"][0]["text"] == f"回执：{cjk_message}"
        assert received_bodies[0]["params"]["arguments"]["message"] == cjk_message
    finally:
        server.shutdown()
        server.server_close()


def test_remote_workspace_stdio_server_subprocess_handles_utf8_cjk_without_pythonutf8_env():
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    env["AGENTPARK_REMOTE_WORKER_ID"] = "worker-1"
    env["AGENTPARK_REMOTE_WORKING_PATH"] = "/workspace"
    req = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "unknown_中文_method",
    }
    payload = (json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "src.remote_workspace.mcp_stdio_server"],
        input=payload,
        capture_output=True,
        env=env,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    assert b"\r\n" not in proc.stdout
    reply = json.loads(proc.stdout.decode("utf-8"))
    assert reply["id"] == 1
    assert "unknown_中文_method" in reply["error"]["message"]
