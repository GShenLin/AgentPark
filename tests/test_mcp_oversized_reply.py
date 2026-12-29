"""Unit and integration tests for MCP stdio oversized reply draining and bridge response cap."""
from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import time

import pytest

from src.mcp.oversized_reply import (
    BoundedAsyncLineReader,
    MAX_ENVELOPE_BYTES,
    MAX_JSON_DEPTH,
    OversizedReplyScanner,
    OversizedReplyUnrecoverableError,
    read_bounded_jsonrpc_line,
    read_bounded_jsonrpc_line_async,
)
from src.mcp.stdio_bridge import DEFAULT_BRIDGE_MAX_RESPONSE_BYTES, StdioMcpBridge
from src.mcp.stdio_session_pool import StdioMcpSessionPool
from src.mcp.stdio_session_worker import StdioSessionKey
from src.providers.curl_types import CurlResponse, CurlTransportError


def test_scanner_recovers_id_before_and_after_multimegabyte_payload():
    big_b64 = "A" * (9 * 1024 * 1024)
    # ID placed AFTER a 9 MiB nested result payload, with escaped quotes & braces inside nested strings.
    raw = (
        '{"jsonrpc":"2.0","result":{"content":[{"type":"text","text":"escaped \\"quote\\" { [ ] } \\\\ '
        + big_b64
        + '"}]},"id":"req-after-9mb"}'
    ).encode("utf-8")

    started = time.monotonic()
    scanner = OversizedReplyScanner(max_recoverable_bytes=16 * 1024 * 1024)
    # Feed in awkward chunk sizes so escapes and quotes straddle boundaries.
    chunk_size = 65537
    for idx in range(0, len(raw), chunk_size):
        scanner.push(raw[idx : idx + chunk_size])
    elapsed = time.monotonic() - started
    assert elapsed < 3.0

    err = scanner.into_error_response(limit_bytes=8 * 1024 * 1024)
    assert err["jsonrpc"] == "2.0"
    assert err["id"] == "req-after-9mb"
    assert err["error"]["code"] == -32603
    assert "8 MiB" in err["error"]["message"]
    assert "may already have completed" in err["error"]["message"]

    # Also verify integer ID before nested error object and array result.
    for payload, expected_id in [
        (b'{"jsonrpc":"2.0","id":42,"error":{"code":-32000,"message":"' + b"x" * 4096 + b'"}}', 42),
        (b'{"jsonrpc":"2.0","id":0,"result":[1,2,3,{"nested":"' + b"y" * 4096 + b'"}]}', 0),
    ]:
        sc = OversizedReplyScanner(payload[:17], max_recoverable_bytes=1024 * 1024)
        sc.push(payload[17:])
        out = sc.into_error_response(limit_bytes=1024)
        assert out["id"] == expected_id
        assert out["error"]["code"] == -32603


@pytest.mark.parametrize(
    "payload",
    [
        # Top-level method (server request reusing a pending ID) must be rejected.
        b'{"jsonrpc":"2.0","id":7,"method":"sampling/createMessage","result":{"x":1}}',
        # Even null method must be rejected.
        b'{"jsonrpc":"2.0","id":7,"method":null,"result":{"x":1}}',
        # Missing / null / boolean IDs must be rejected.
        b'{"jsonrpc":"2.0","result":{"x":1}}',
        b'{"jsonrpc":"2.0","id":null,"result":{"x":1}}',
        b'{"jsonrpc":"2.0","id":true,"result":{"x":1}}',
        b'{"jsonrpc":"2.0","id":false,"result":{"x":1}}',
        # Positional array must be rejected.
        b'["2.0", 7, {"x": 1}]',
        # Wrong jsonrpc version or missing/both body keys.
        b'{"jsonrpc":"1.0","id":7,"result":{"x":1}}',
        b'{"jsonrpc":"2.0","id":7}',
        b'{"jsonrpc":"2.0","id":7,"result":{},"error":{"code":-1}}',
        # Unclosed / malformed JSON.
        b'{"jsonrpc":"2.0","id":7,"result":{"x":"unclosed}',
        b'{"jsonrpc":"2.0","id":7,"result":{}} trailing',
    ],
)
def test_scanner_rejects_unrecoverable_envelopes(payload: bytes):
    scanner = OversizedReplyScanner(max_recoverable_bytes=1024 * 1024)
    scanner.push(payload)
    with pytest.raises(OversizedReplyUnrecoverableError):
        scanner.into_error_response(limit_bytes=1024)


def test_scanner_enforces_drain_budget_depth_brackets_and_envelope_size():
    # Exceeds drain budget.
    sc_budget = OversizedReplyScanner(max_recoverable_bytes=64)
    with pytest.raises(OversizedReplyUnrecoverableError, match="drain budget"):
        sc_budget.push(b"x" * 65)

    # Exceeds MAX_JSON_DEPTH.
    sc_depth = OversizedReplyScanner()
    with pytest.raises(OversizedReplyUnrecoverableError):
        sc_depth.push(b"{" * (MAX_JSON_DEPTH + 1))

    # Mismatched brackets.
    sc_mismatch = OversizedReplyScanner()
    with pytest.raises(OversizedReplyUnrecoverableError):
        sc_mismatch.push(b'{"jsonrpc":"2.0","id":1,"result":[1,2}}')

    # Outer envelope exceeds MAX_ENVELOPE_BYTES (huge top-level string).
    sc_env = OversizedReplyScanner()
    with pytest.raises(OversizedReplyUnrecoverableError):
        sc_env.push(b'{"jsonrpc":"2.0","id":"' + b"z" * (MAX_ENVELOPE_BYTES + 10) + b'","result":{}}')


def test_read_bounded_jsonrpc_line_sync_drains_oversized_and_preserves_next_line():
    normal1 = b'{"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n'
    oversized = (
        b'{"jsonrpc":"2.0","result":{"blob":"' + b"B" * 8000 + b'"},"id":2}\n'
    )
    normal3 = b'{"jsonrpc":"2.0","id":3,"result":{"after":true}}\n'
    stream = io.BytesIO(normal1 + oversized + normal3)

    line1, was1 = read_bounded_jsonrpc_line(stream, max_line_bytes=2048, max_recoverable_bytes=32768)
    assert not was1 and line1 == normal1

    line2, was2 = read_bounded_jsonrpc_line(stream, max_line_bytes=2048, max_recoverable_bytes=32768)
    assert was2
    parsed2 = json.loads(line2.decode("utf-8"))
    assert parsed2["id"] == 2
    assert parsed2["error"]["code"] == -32603

    line3, was3 = read_bounded_jsonrpc_line(stream, max_line_bytes=2048, max_recoverable_bytes=32768)
    assert not was3 and line3 == normal3

    eof_line, eof_flag = read_bounded_jsonrpc_line(stream, max_line_bytes=2048, max_recoverable_bytes=32768)
    assert eof_line == b"" and not eof_flag

    # EOF mid-oversized-line is unrecoverable.
    truncated = io.BytesIO(b'{"jsonrpc":"2.0","id":9,"result":{"blob":"' + b"C" * 4000)
    with pytest.raises(OversizedReplyUnrecoverableError, match="EOF"):
        read_bounded_jsonrpc_line(truncated, max_line_bytes=1024, max_recoverable_bytes=16384)


def test_read_bounded_jsonrpc_line_async_supports_asyncio_and_anyio_streams():
    async def _run():
        # 1. asyncio.StreamReader with small internal limit (testing LimitOverrunError chunking).
        reader = asyncio.StreamReader(limit=512)
        line_ok = b'{"jsonrpc":"2.0","id":10,"result":{"ok":1}}\n'
        line_big = b'{"jsonrpc":"2.0","result":{"data":"' + b"D" * 6000 + b'"},"id":11}\n'
        line_next = b'{"jsonrpc":"2.0","id":12,"result":{"ok":2}}\n'
        reader.feed_data(line_ok + line_big + line_next)
        reader.feed_eof()

        r1, o1 = await read_bounded_jsonrpc_line_async(reader, max_line_bytes=2048, max_recoverable_bytes=32768)
        assert not o1 and r1 == line_ok
        r2, o2 = await read_bounded_jsonrpc_line_async(reader, max_line_bytes=2048, max_recoverable_bytes=32768)
        assert o2 and json.loads(r2.decode("utf-8"))["id"] == 11
        r3, o3 = await read_bounded_jsonrpc_line_async(reader, max_line_bytes=2048, max_recoverable_bytes=32768)
        assert not o3 and r3 == line_next
        r4, o4 = await read_bounded_jsonrpc_line_async(reader, max_line_bytes=2048, max_recoverable_bytes=32768)
        assert r4 == b"" and not o4

        # 2. anyio-style receive() stream delivering multiple lines in one chunk.
        class _FakeAnyioStream:
            def __init__(self, chunks: list[bytes]) -> None:
                self._chunks = list(chunks)

            async def receive(self, max_bytes: int = 65536) -> bytes:
                if not self._chunks:
                    import anyio
                    raise anyio.EndOfStream
                return self._chunks.pop(0)

        combined = line_big + line_next
        fake = _FakeAnyioStream([combined[:3000], combined[3000:]])
        bounded = BoundedAsyncLineReader(fake, max_line_bytes=2048, max_recoverable_bytes=32768)
        b1, f1 = await bounded.read_line()
        assert f1 and json.loads(b1.decode("utf-8"))["id"] == 11
        b2, f2 = await bounded.read_line()
        assert not f2 and b2 == line_next
        b3, f3 = await bounded.read_line()
        assert b3 == b"" and not f3

    asyncio.run(_run())


def _write_oversized_mcp_server(path) -> None:
    path.write_text(
        r'''
import json, os, sys

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")

STATE = {}
PID = os.getpid()
TOOLS = [
    {"name": "set_val", "description": "Set", "inputSchema": {"type": "object", "properties": {"k": {"type": "string"}, "v": {"type": "string"}}}},
    {"name": "get_val", "description": "Get", "inputSchema": {"type": "object", "properties": {"k": {"type": "string"}}}},
    {"name": "huge_ok", "description": "Emit oversized response", "inputSchema": {"type": "object", "properties": {"size": {"type": "integer"}}}},
    {"name": "huge_method_spoof", "description": "Emit oversized request with method", "inputSchema": {"type": "object", "properties": {"size": {"type": "integer"}}}},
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
        resp = {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "oversized-test", "version": "1.0"}}}
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()
    elif req_id is None:
        continue
    elif method == "tools/list":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}) + "\n")
        sys.stdout.flush()
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "set_val":
            STATE[args["k"]] = args["v"]
            resp = {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": json.dumps({"pid": PID, "ok": True})}], "isError": False}}
            sys.stdout.write(json.dumps(resp) + "\n")
        elif name == "get_val":
            resp = {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": json.dumps({"pid": PID, "v": STATE.get(args["k"])})}], "isError": False}}
            sys.stdout.write(json.dumps(resp) + "\n")
        elif name == "huge_ok":
            size = int(args.get("size") or 32768)
            # Put id AFTER huge nested result to prove streaming collapse recovers trailing id.
            raw_line = '{"jsonrpc":"2.0","result":{"content":[{"type":"text","text":"' + ("Z" * size) + '"}],"isError":false},"id":' + json.dumps(req_id) + '}\n'
            sys.stdout.write(raw_line)
        elif name == "huge_method_spoof":
            size = int(args.get("size") or 32768)
            raw_line = '{"jsonrpc":"2.0","id":' + json.dumps(req_id) + ',"method":"sampling/createMessage","result":{"data":"' + ("M" * size) + '"}}\n'
            sys.stdout.write(raw_line)
        else:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "unknown"}}) + "\n")
        sys.stdout.flush()
''',
        encoding="utf-8",
    )


def test_persistent_stdio_session_survives_recoverable_oversized_reply_and_recycles_unrecoverable(tmp_path, monkeypatch):
    from mcp.shared.exceptions import McpError

    script = tmp_path / "oversized_server.py"
    _write_oversized_mcp_server(script)
    monkeypatch.setenv("AGENTPARK_MCP_MAX_LINE_BYTES", "8192")
    monkeypatch.setenv("AGENTPARK_MCP_MAX_RECOVERABLE_BYTES", "131072")

    pool = StdioMcpSessionPool()
    key = StdioSessionKey(
        server_name="oversized-test",
        command=sys.executable,
        args=(str(script),),
        cwd=str(tmp_path),
        env=(),
        elicitation_enabled=False,
    )

    async def call_tool(name: str, arguments: dict):
        async def _op(session):
            return await session.call_tool(name, arguments)
        return _op

    try:
        r1 = pool.run_operation_sync(key, asyncio.run(call_tool("set_val", {"k": "sword", "v": "excalibur"})))
        d1 = json.loads(r1.content[0].text)
        pid1 = d1["pid"]

        # 1. Recoverable oversized reply (> 8 KiB, <= 128 KiB): fails ONLY this call.
        with pytest.raises(McpError) as exc_info:
            pool.run_operation_sync(key, asyncio.run(call_tool("huge_ok", {"size": 32768})))
        assert "may already have completed" in str(exc_info.value)
        assert "MiB" in str(exc_info.value)

        # 2. Persistent session MUST still be alive on the exact same PID with state preserved!
        r2 = pool.run_operation_sync(key, asyncio.run(call_tool("get_val", {"k": "sword"})))
        d2 = json.loads(r2.content[0].text)
        assert d2["pid"] == pid1
        assert d2["v"] == "excalibur"

        # 3. Unrecoverable oversized reply (spoofed top-level "method") closes transport cleanly.
        with pytest.raises(Exception):
            pool.run_operation_sync(key, asyncio.run(call_tool("huge_method_spoof", {"size": 32768})))

        # 4. Subsequent call gets a freshly recycled process (new PID, clean state).
        r3 = pool.run_operation_sync(key, asyncio.run(call_tool("get_val", {"k": "sword"})))
        d3 = json.loads(r3.content[0].text)
        assert d3["pid"] != pid1
        assert d3["v"] is None
    finally:
        pool.close_all()


def test_stdio_bridge_enforces_max_response_bytes_and_stays_alive(monkeypatch):
    seen_limits: list[int | None] = []
    call_count = 0

    def fake_request(self, *, url, method="GET", headers=None, body=None, timeout_sec=180.0, max_response_bytes=None, **kwargs):
        nonlocal call_count
        call_count += 1
        seen_limits.append(max_response_bytes)
        req = json.loads(body.decode("utf-8"))
        if req["id"] == 1:
            raise CurlTransportError("Maximum file size exceeded", curl_exit_code=63)
        if req["id"] == 2:
            # Even if a transport ignores max_response_bytes, bridge post-check catches it.
            return CurlResponse("x" * (max_response_bytes + 100), 200, headers={"content-type": "application/json"})
        return CurlResponse(
            json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"ok": True}}),
            200,
            headers={"content-type": "application/json"},
        )

    monkeypatch.setattr("src.mcp.stdio_bridge.CurlHttpTransport.request", fake_request)
    monkeypatch.setenv("AGENTPARK_MCP_BRIDGE_MAX_RESPONSE_BYTES", "4096")

    bridge = StdioMcpBridge(endpoint="http://127.0.0.1:8766/mcp", reconnect_timeout_sec=5.0)
    assert bridge.max_response_bytes == 4096

    stdin = io.StringIO(
        '{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'
        '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"big"}}\n'
        '{"jsonrpc":"2.0","id":3,"method":"tools/list"}\n'
    )
    stdout = io.StringIO()
    assert bridge.serve(stdin=stdin, stdout=stdout) == 0

    replies = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert len(replies) == 3
    # Both oversized responses produce clean JSON-RPC -32603 errors without retrying!
    assert call_count == 3
    assert seen_limits == [4096, 4096, 4096]
    assert replies[0]["id"] == 1 and replies[0]["error"]["code"] == -32603
    assert "MiB" in replies[0]["error"]["message"]
    assert replies[1]["id"] == 2 and replies[1]["error"]["code"] == -32603
    # Bridge stays alive and handles request 3 cleanly.
    assert replies[2] == {"jsonrpc": "2.0", "id": 3, "result": {"ok": True}}

    # Default limit check when env is unset.
    monkeypatch.delenv("AGENTPARK_MCP_BRIDGE_MAX_RESPONSE_BYTES", raising=False)
    default_bridge = StdioMcpBridge(endpoint="http://127.0.0.1:8766/mcp")
    assert default_bridge.max_response_bytes == DEFAULT_BRIDGE_MAX_RESPONSE_BYTES
