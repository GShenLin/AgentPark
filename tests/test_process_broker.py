"""Regression tests for Process Broker protocol v2, atomic RPC commit, eviction, and MCP bridge recovery."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

import pytest

from src.harness.jsonl_process import JsonlProcess
from src.mcp.stdio_bridge import StdioMcpBridge
from src.process_broker import (
    BrokerError,
    BrokerStaleWriterError,
    ProcessBrokerClient,
    broker_state_path,
    shutdown_workspace_process_broker,
)
from src.providers.curl_types import CurlHttpError, CurlNetworkError, CurlResponse


def pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) and int(code.value) == 259)
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def wait_until(predicate, *, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return bool(predicate())


@pytest.fixture
def isolated_broker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setenv("AGENTPARK_PROCESS_BROKER_ROOT", str(root))
    monkeypatch.delenv("AGENTPARK_DISABLE_PROCESS_BROKER", raising=False)
    broker = ProcessBrokerClient(str(root))
    try:
        yield root, broker
    finally:
        shutdown_workspace_process_broker(str(root))


def test_broker_detach_writer_generation_and_stale_close_cannot_kill_new_owner(isolated_broker):
    root, broker = isolated_broker
    child_script = """
import json, os, subprocess, sys, time
grandchild = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(120)"],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
print(json.dumps({"event": "ready", "pid": os.getpid(), "grandchild_pid": grandchild.pid}), flush=True)
for raw in sys.stdin:
    msg = json.loads(raw)
    if msg.get("cmd") == "emit_delayed":
        time.sleep(0.2)
        print(json.dumps({"event": "delayed", "tag": msg["tag"], "pid": os.getpid()}), flush=True)
    elif msg.get("cmd") == "echo":
        print(json.dumps({"event": "echo", "tag": msg["tag"], "pid": os.getpid()}), flush=True)
"""
    proc = JsonlProcess.open_broker(
        broker,
        process_key="test:grandchild",
        argv=[sys.executable, "-u", "-c", child_script],
        cwd=str(root),
        env=dict(os.environ, PYTHONIOENCODING="utf-8"),
        signature="sig-v1",
        metadata={"kind": "test"},
    )
    ready = proc.receive()
    child_pid = int(ready["pid"])
    grandchild_pid = int(ready["grandchild_pid"])
    assert pid_is_alive(child_pid) and pid_is_alive(grandchild_pid)

    old_gen = proc.writer_generation
    proc.send({"cmd": "emit_delayed", "tag": "during-restart"})
    saved_seq = proc.consumed_seq
    process_id = proc.broker_process_id

    # Claim ownership from a fresh server while the old client still exists.
    fresh_broker = ProcessBrokerClient(str(root), auto_launch=False)
    reattached = JsonlProcess.attach_broker(fresh_broker, process_id=process_id, after_seq=saved_seq)
    try:
        # Stale writer MUST be rejected on write AND MUST NOT kill the new owner on close().
        with pytest.raises(BrokerStaleWriterError):
            fresh_broker.write("{}\n", process_id=process_id, writer_generation=old_gen)
        proc.close()
        assert pid_is_alive(child_pid) and pid_is_alive(grandchild_pid)

        assert reattached.receive() == {"event": "delayed", "tag": "during-restart", "pid": child_pid}
        reattached.send({"cmd": "echo", "tag": "after-restart"})
        assert reattached.receive() == {"event": "echo", "tag": "after-restart", "pid": child_pid}
    finally:
        reattached.close()

    assert wait_until(lambda: not pid_is_alive(child_pid), timeout=8.0)
    assert wait_until(lambda: not pid_is_alive(grandchild_pid), timeout=8.0)


def test_broker_atomic_rpc_monotonicity_and_idle_eviction_guard(isolated_broker):
    root, broker = isolated_broker
    echo_script = "import json, sys\nfor raw in sys.stdin:\n    print(raw.strip(), flush=True)\n"
    proc = JsonlProcess.open_broker(
        broker,
        process_key="test:rpc",
        argv=[sys.executable, "-u", "-c", echo_script],
        cwd=str(root),
        env=dict(os.environ),
    )
    try:
        pid = proc.broker_process_id
        gen = int(proc.writer_generation or 1)
        # Generic set_metadata must reject reserved protocol keys.
        with pytest.raises(BrokerError, match="Protocol metadata keys"):
            broker.set_metadata(process_id=pid, metadata={"acp_sequence": 0}, writer_generation=gen)

        snap = broker.send_rpc(
            process_id=pid,
            request_id=1,
            method="session/prompt",
            data='{"jsonrpc":"2.0","id":1,"method":"session/prompt"}\n',
            writer_generation=gen,
        )
        assert snap["rpc_sequence"] == 1
        assert snap["rpc_inflight"] == {"1": "session/prompt"}

        # Duplicate / non-monotonic request_id must be rejected.
        with pytest.raises(BrokerError, match="Non-monotonic"):
            broker.send_rpc(
                process_id=pid,
                request_id=1,
                method="session/prompt",
                data='{"jsonrpc":"2.0","id":1}\n',
                writer_generation=gen,
            )

        # Idle-only eviction MUST refuse to close a child with inflight RPC.
        assert broker.close_process(process_id=pid, writer_generation=gen, force_admin=True, require_idle=True) is False
        assert proc.receive()["id"] == 1
        # Validation failure on complete_rpc MUST have zero side effects (id=1 stays inflight!).
        with pytest.raises(BrokerError, match="past last_seq"):
            broker.complete_rpc(process_id=pid, request_id=1, applied_seq=999, writer_generation=gen)
        assert broker.inspect(process_id=pid)["rpc_inflight"] == {"1": "session/prompt"}

        snap2 = broker.complete_rpc(process_id=pid, request_id=1, applied_seq=proc.applied_seq, writer_generation=gen)
        assert snap2["rpc_inflight"] == {}
        assert snap2["rpc_acked_seq"] == proc.applied_seq
        # Cursor regression AND past-last_seq advances must both be rejected.
        with pytest.raises(BrokerError, match="regress"):
            broker.ack_seq(process_id=pid, applied_seq=0, writer_generation=gen)
        with pytest.raises(BrokerError, match="past last_seq"):
            broker.ack_seq(process_id=pid, applied_seq=999, writer_generation=gen)
    finally:
        proc.close()


def test_broker_shutdown_synchronously_terminates_children_before_returning(isolated_broker):
    root, broker = isolated_broker
    child_script = """
import json, os, subprocess, sys
grandchild = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(120)"],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
print(json.dumps({"pid": os.getpid(), "grandchild_pid": grandchild.pid}), flush=True)
sys.stdin.readline()
"""
    proc = JsonlProcess.open_broker(
        broker,
        process_key="test:shutdown",
        argv=[sys.executable, "-u", "-c", child_script],
        cwd=str(root),
        env=dict(os.environ, PYTHONIOENCODING="utf-8"),
    )
    ready = proc.receive()
    child_pid = int(ready["pid"])
    grandchild_pid = int(ready["grandchild_pid"])
    proc.detach()

    assert shutdown_workspace_process_broker(str(root)) is True
    assert not pid_is_alive(child_pid)
    assert not pid_is_alive(grandchild_pid)
    assert not os.path.exists(broker_state_path(str(root)))


def test_broker_nonblocking_ping_and_list_while_child_stalls_stdin(isolated_broker):
    root, broker = isolated_broker
    stall_script = "import json, sys, time; print(json.dumps({'ok': 1}), flush=True); time.sleep(30)"
    proc = JsonlProcess.open_broker(
        broker,
        process_key="test:stall",
        argv=[sys.executable, "-u", "-c", stall_script],
        cwd=str(root),
        env=dict(os.environ),
    )
    try:
        assert proc.receive() == {"ok": 1}
        broker.write("x" * (512 * 1024) + "\n", process_id=proc.broker_process_id, writer_generation=int(proc.writer_generation))
        started = time.monotonic()
        assert broker.ping()["ok"] is True
        assert len(broker.list_processes()) == 1
        assert time.monotonic() - started < 2.0
    finally:
        proc.close()


def test_stdio_mcp_bridge_strict_stale_session_and_no_infinite_loop():
    calls: list[tuple[str, str]] = []
    behavior = {"mode": "normal"}

    class FakeTransport:
        def request(self, *, url, method="GET", headers=None, body=None, timeout_sec=180.0, **kwargs):
            req = json.loads(body.decode("utf-8"))
            rpc_method = req.get("method", "")
            sid = (headers or {}).get("mcp-session-id", "")
            calls.append((rpc_method, sid))

            if rpc_method == "initialize":
                if behavior["mode"] == "init_404_loop":
                    raise CurlHttpError(
                        CurlResponse(
                            json.dumps({"jsonrpc": "2.0", "id": "server-error", "error": {"code": -32600, "message": "Session not found"}}),
                            404,
                        )
                    )
                if behavior["mode"] == "init_bad_id":
                    return CurlResponse(
                        json.dumps({"jsonrpc": "2.0", "id": 777, "result": {"protocolVersion": "2025-03-26"}}),
                        200,
                        headers={"content-type": "application/json", "mcp-session-id": "sess-bad"},
                    )
                new_sid = "sess-v1" if behavior["mode"] == "normal" else "sess-v2"
                return CurlResponse(
                    json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": "2025-03-26"}}),
                    200,
                    headers={"content-type": "application/json", "mcp-session-id": new_sid},
                )
            if rpc_method == "notifications/initialized":
                return CurlResponse("", 202)
            if rpc_method == "tools/call":
                mode = behavior["mode"]
                if mode == "sent_drop":
                    raise CurlNetworkError("Connection reset after send", unsent=False, curl_exit_code=56)
                if mode == "unsent_drop":
                    behavior["mode"] = "recovered"
                    raise CurlNetworkError("Connection refused", unsent=True, curl_exit_code=7)
                if mode == "business_400_with_invalid_session_text":
                    raise CurlHttpError(
                        CurlResponse(
                            json.dumps({
                                "jsonrpc": "2.0",
                                "id": req["id"],
                                "error": {"code": -32602, "message": "Invalid session_id parameter for target node"},
                            }),
                            400,
                        )
                    )
                if mode == "plaintext_404":
                    raise CurlHttpError(CurlResponse("Session not found", 404))
                if mode == "incomplete_json_404":
                    raise CurlHttpError(
                        CurlResponse(json.dumps({"error": {"code": -32600, "message": "Session not found"}}), 404)
                    )
                if mode in {"sdk_stale_404", "init_404_loop", "init_bad_id"}:
                    if mode == "sdk_stale_404":
                        behavior["mode"] = "recovered"
                    raise CurlHttpError(
                        CurlResponse(
                            json.dumps({"jsonrpc": "2.0", "id": "server-error", "error": {"code": -32600, "message": "Session not found"}}),
                            404,
                        )
                    )
                return CurlResponse(
                    json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"ok": True}}),
                    200,
                    headers={"content-type": "application/json"},
                )
            raise AssertionError(f"Unexpected method: {rpc_method}")

    bridge = StdioMcpBridge(
        endpoint="http://127.0.0.1:8766/mcp",
        reconnect_timeout_sec=2.0,
        transport=FakeTransport(),
    )
    bridge.forward_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}))
    bridge.forward_line(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}))
    assert bridge.session_id == "sess-v1"

    # 1. Business 400 containing "Invalid session_id" text + caller id MUST NOT replay!
    calls.clear()
    behavior["mode"] = "business_400_with_invalid_session_text"
    reply = json.loads(bridge.forward_line(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "dispatchGroupTask"}}))[0])
    assert "error" in reply
    assert calls == [("tools/call", "sess-v1")]
    assert bridge.session_id == "sess-v1"

    # 2. Non-idempotent unsent=False MUST NOT replay!
    calls.clear()
    behavior["mode"] = "sent_drop"
    reply = json.loads(bridge.forward_line(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "dispatchGroupTask"}}))[0])
    assert "error" in reply
    assert calls == [("tools/call", "sess-v1")]

    # 3. Plain-text 404 and incomplete JSON 404 MUST NOT replay non-idempotent tools/call!
    for bad_mode, req_id in (("plaintext_404", 41), ("incomplete_json_404", 42)):
        calls.clear()
        behavior["mode"] = bad_mode
        reply = json.loads(bridge.forward_line(json.dumps({"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": "dispatchGroupTask"}}))[0])
        assert "error" in reply
        assert calls == [("tools/call", "sess-v1")]

    # 4. If initialize itself returns 404 or mismatched id during recovery, fail immediately (no retry loop!).
    for fail_mode, req_id in (("init_404_loop", 43), ("init_bad_id", 44)):
        calls.clear()
        behavior["mode"] = fail_mode
        reply = json.loads(bridge.forward_line(json.dumps({"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": "dispatchGroupTask"}}))[0])
        assert "error" in reply
        assert calls == [("tools/call", "sess-v1"), ("initialize", "")]

    # 5. Exact SDK 404 stale session re-initializes once and succeeds.
    calls.clear()
    behavior["mode"] = "sdk_stale_404"
    reply = json.loads(bridge.forward_line(json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "dispatchGroupTask"}}))[0])
    assert reply["result"] == {"ok": True}
    assert bridge.session_id == "sess-v2"

    # 5. Provably unsent transport failure retries after re-init and succeeds.
    calls.clear()
    behavior["mode"] = "unsent_drop"
    reply = json.loads(bridge.forward_line(json.dumps({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "dispatchGroupTask"}}))[0])
    assert reply["result"] == {"ok": True}
