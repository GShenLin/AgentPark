"""Regression tests for Process Broker cursor streaming, mid-turn checkpoints, and buffer-gap recovery."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

import pytest

import src.harness.acp_turn as acp_turn_mod
import src.process_broker.managed_child as managed_child_mod
from src.harness.acp_broker_attach import (
    commit_versioned_broker_state,
    record_broker_acp_ready,
    retire_desynchronized_broker_process,
    try_attach_broker_acp_session,
)
from src.harness.acp_client import AcpClient
from src.harness.acp_session_state import AcpSessionState
from src.harness.acp_turn import run_acp_turn
from src.harness.adapters.acp_agent import Adapter
from src.harness.events import HarnessEvents
from src.harness.jsonl_process import JsonlProcess
from src.process_broker import (
    BrokerBufferGapError,
    BrokerStaleWriterError,
    BrokerStreamDisconnectedError,
    ProcessBrokerClient,
)
from src.process_broker.daemon import ProcessBrokerServer
from src.process_broker.stdout_buffer import StdoutRingBuffer


def _start_test_broker(tmp_path: Path):
    server = ProcessBrokerServer(str(tmp_path), host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    client = ProcessBrokerClient(str(tmp_path), endpoint=server.endpoint, auto_launch=False)
    return server, thread, client


def _stop_test_broker(server: ProcessBrokerServer, thread: threading.Thread) -> None:
    server.shutdown_event.set()
    server.shutdown()
    server.server_close()
    server.drain_and_close_all_children()
    thread.join(timeout=5.0)


def test_stdout_ring_buffer_eviction_and_gap_boundaries():
    buf = StdoutRingBuffer(max_events=4, max_bytes=1024)
    for i in range(1, 7):
        assert buf.append(f"line-{i}\n") == i

    assert buf.last_seq == 6
    assert buf.min_seq == 3
    assert buf.evicted_any is True
    assert buf.gap_for(1) == {"requested_after_seq": 1, "first_available_seq": 3}
    assert buf.gap_for(2) is None
    assert buf.slice_after(2) == [(3, "line-3\n"), (4, "line-4\n"), (5, "line-5\n"), (6, "line-6\n")]
    assert buf.slice_after(3, limit=2) == [(4, "line-4\n"), (5, "line-5\n")]


def test_broker_cursor_streaming_handles_large_burst_without_queue_overflow(tmp_path: Path):
    """A burst >1024 stdout JSONL lines must not trigger spurious subscriber queue overflow."""
    server, thread, broker = _start_test_broker(tmp_path)
    total = 2500
    child_code = (
        "import json, sys\n"
        f"for i in range(1, {total + 1}):\n"
        "    sys.stdout.write(json.dumps({'seq_marker': i}) + '\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.readline()\n"
    )
    proc = None
    try:
        proc = JsonlProcess.open_broker(
            broker,
            process_key="burst-test",
            argv=[sys.executable, "-u", "-c", child_code],
            cwd=str(tmp_path),
        )
        # Wait until the child has emitted all 2500 lines into the Broker ring buffer before reading.
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            snap = broker.inspect(process_id=proc.broker_process_id)
            if snap and int(snap.get("last_seq", 0)) >= total:
                break
            time.sleep(0.02)

        received = []
        for _ in range(total):
            msg = proc.receive()
            received.append(msg["seq_marker"])
        assert received == list(range(1, total + 1))
        assert not proc.broker_stream_lost
    finally:
        if proc is not None:
            proc.close()
        _stop_test_broker(server, thread)


def test_run_acp_turn_checkpoints_broker_acked_seq_mid_turn(tmp_path: Path, monkeypatch):
    """Long ACP turns must advance Broker rpc_acked_seq mid-turn and persist dirty tool state atomically."""
    monkeypatch.setattr(acp_turn_mod, "BROKER_CHECKPOINT_EVENT_INTERVAL", 20)
    monkeypatch.setattr(acp_turn_mod, "BROKER_CHECKPOINT_TIME_INTERVAL", 60.0)
    server, thread, broker = _start_test_broker(tmp_path)

    # Mock ACP child that emits 35 streaming text chunks, starts a tool, waits for a second
    # round of 25 chunks, completes the tool, and waits for a release signal before returning end_turn.
    child_code = """
import json, sys, time

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
    sys.stdout.flush()

for raw in sys.stdin:
    req = json.loads(raw)
    method = req.get("method")
    req_id = req.get("id")
    if method == "session/prompt":
        sid = req["params"]["sessionId"]
        for i in range(25):
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "a"}}},
            })
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": sid, "update": {"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "work", "status": "in_progress"}},
        })
        for i in range(25):
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "b"}}},
            })
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": sid, "update": {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "completed", "rawOutput": "ok"}},
        })
        emit({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
"""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    adapter = Adapter()
    adapter.state_dir = state_dir
    adapter.session_id = "s-mid"
    adapter.session_state = AcpSessionState(target_id="codex_acp", session_id="s-mid")

    observed_mid_turn_acks: list[tuple[int, int, dict]] = []
    orig_commit = adapter._commit_broker_state

    def tracked_checkpoint():
        adapter._checkpoint_broker_state()
        snap = broker.inspect(process_id=adapter.client.broker_process_id)
        if snap is not None:
            observed_mid_turn_acks.append((
                int(snap["rpc_acked_seq"]),
                int(snap["state_version"]),
                dict(adapter.session_state.pending_tools),
            ))

    client = None
    try:
        events = HarnessEvents("acp_agent", "codex", None)
        client = AcpClient.open_broker(
            broker,
            process_key="acp-mid-checkpoint",
            argv=[sys.executable, "-u", "-c", child_code],
            cwd=str(tmp_path),
            on_update=lambda _p: None,
        )
        adapter.client = client
        record_broker_acp_ready(
            client,
            session_id="s-mid",
            target_id="codex_acp",
            capabilities={},
            steering_supported=False,
            prompt_capabilities={},
            session_state=adapter.session_state,
            state_dir=state_dir,
        )
        adapter._state_dirty = False
        initial_ver = int(client.broker_state_version)
        assert initial_ver == 1

        req = SimpleNamespace(instruction="", cancel_source=None)
        result = run_acp_turn(
            client,
            "s-mid",
            "go",
            req,
            events,
            pending_tools=adapter.session_state.pending_tools,
            on_pending_tools_update=adapter._handle_pending_tools_update,
            on_state_update=adapter._handle_state_update,
            on_commit_broker_state=orig_commit,
            on_checkpoint_broker_state=tracked_checkpoint,
        )
        assert result.text == "b" * 25
        # At least two mid-turn checkpoints should have fired (at ~20 and ~40 events) BEFORE end_turn.
        assert len(observed_mid_turn_acks) >= 2
        # First checkpoint (pure text chunks) advanced rpc_acked_seq WITHOUT bumping state_version.
        assert observed_mid_turn_acks[0][0] >= 20
        assert observed_mid_turn_acks[0][1] == initial_ver
        # Second checkpoint (with tool t1 active) advanced BOTH rpc_acked_seq AND state_version with pending_tools.
        assert observed_mid_turn_acks[1][0] >= 40
        assert observed_mid_turn_acks[1][1] == initial_ver + 1
        assert "t1" in observed_mid_turn_acks[1][2]
        # Final state has pending_tools cleared and full rpc_acked_seq committed.
        final_snap = broker.inspect(process_id=client.broker_process_id)
        assert final_snap is not None
        assert final_snap["rpc_acked_seq"] == final_snap["last_seq"]
        assert adapter.session_state.pending_tools == {}
    finally:
        if client is not None:
            client.close()
        _stop_test_broker(server, thread)


def test_acp_adapter_open_auto_recovers_from_buffer_gap_via_session_resume(tmp_path: Path, monkeypatch):
    """Adapter.open() must retire a buffer-gapped Broker child and cold-restart via session/resume."""
    import src.harness.adapters.acp_agent as acp_agent_mod

    monkeypatch.setattr(managed_child_mod, "MAX_BUFFER_EVENTS", 16)
    server, thread, broker = _start_test_broker(tmp_path)
    monkeypatch.setattr(acp_agent_mod, "get_workspace_process_broker", lambda: broker)
    monkeypatch.setattr(acp_agent_mod, "build_acp_mcp_servers", lambda _req, **_kw: [])

    child_code = """
import json, sys

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for raw in sys.stdin:
    req = json.loads(raw)
    method = req.get("method")
    req_id = req.get("id")
    if method == "initialize":
        emit({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": 1,
                "agentCapabilities": {"sessionCapabilities": {"resume": {}}},
            },
        })
    elif method == "session/new":
        emit({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": "sid-recover"}})
    elif method == "session/resume":
        emit({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": req["params"]["sessionId"]}})
    elif method == "flood":
        for i in range(60):
            emit({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "sid-recover", "i": i}})
    elif method == "session/prompt":
        sid = req["params"]["sessionId"]
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "recovered-ok"}}},
        })
        emit({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
"""
    state_dir = tmp_path / "acp_state"
    state_dir.mkdir()
    argv = [sys.executable, "-u", "-c", child_code]
    request = SimpleNamespace(
        cwd=str(tmp_path),
        state_dir=state_dir,
        cancel_source=None,
        remote_enabled=False,
        graph_id="default",
        node_instance_id="Codex",
        session_id="sess-1",
        instruction="",
        approval_mode="yolo",
        group_graph_dir="",
        group_id="",
        active_group_dispatch_id="",
        access_role="developer",
    )
    adapter = Adapter()
    try:
        adapter._pending_signature = ("sig", "v1")
        adapter._pending_context = SimpleNamespace(node_directory=str(tmp_path), values={})
        adapter.open(request, argv, {}, ("codex_acp", {}), HarnessEvents("acp_agent", "codex", None))
        old_proc_id = adapter.client.broker_process_id
        assert adapter.session_id == "sid-recover"

        # Flood child stdout without acking and detach locally to simulate overflow + evicted ring buffer.
        adapter.client.send({"jsonrpc": "2.0", "id": 999, "method": "flood", "params": {}})
        adapter.detach(ack_cursor=False, clear_ownership=False)

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            snap = broker.inspect(process_id=old_proc_id)
            if snap and int(snap["min_seq"]) > 10:
                break
            time.sleep(0.02)
        snap = broker.inspect(process_id=old_proc_id)
        assert snap is not None and int(snap["min_seq"]) > 10

        # Re-open must transparently detect BrokerBufferGapError, retire old_proc_id, and resume session.
        adapter._pending_signature = ("sig", "v1")
        adapter._pending_context = SimpleNamespace(node_directory=str(tmp_path), values={})
        adapter.open(request, argv, {}, ("codex_acp", {}), HarnessEvents("acp_agent", "codex", None))
        new_proc_id = adapter.client.broker_process_id
        assert new_proc_id != old_proc_id
        assert broker.inspect(process_id=old_proc_id) is None
        assert adapter.session_id == "sid-recover"

        # And a prompt turn works immediately on the recovered session.
        result = adapter.turn("hello", request, HarnessEvents("acp_agent", "codex", None))
        assert result.text == "recovered-ok"
    finally:
        adapter.close()
        _stop_test_broker(server, thread)


def test_buffer_gap_raises_typed_error_and_retires_owned_process_with_writer_fencing(tmp_path: Path, monkeypatch):
    """Buffer gap raises BrokerBufferGapError; owned process retires cleanly, stale writer is fenced."""
    monkeypatch.setattr(managed_child_mod, "MAX_BUFFER_EVENTS", 16)
    server, thread, broker = _start_test_broker(tmp_path)

    child_code = """
import json, sys, time

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for raw in sys.stdin:
    req = json.loads(raw)
    if req.get("method") == "flood":
        for i in range(60):
            emit({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "s-gap", "i": i}})
"""
    state_dir = tmp_path / "gap_state"
    state_dir.mkdir()
    try:
        proc = JsonlProcess.open_broker(
            broker,
            process_key="acp_agent:gap-test",
            argv=[sys.executable, "-u", "-c", child_code],
            cwd=str(tmp_path),
            signature="sig-gap",
            metadata={"harness_id": "acp_agent", "acp_ready": False},
        )
        proc_id = proc.broker_process_id
        session_state = AcpSessionState(target_id="codex_acp", session_id="s-gap")
        # Commit initial v1 state at rpc_acked_seq=0.
        client = AcpClient(
            on_update=lambda _p: None,
            _broker=broker,
            _broker_process_id=proc_id,
            _broker_after_seq=0,
            _broker_writer_generation=proc.writer_generation,
        )
        # Detach the first raw subscriber so only client tracks it.
        proc.detach()
        record_broker_acp_ready(
            client,
            session_id="s-gap",
            target_id="codex_acp",
            capabilities={},
            steering_supported=False,
            prompt_capabilities={},
            session_state=session_state,
            state_dir=state_dir,
            on_after_commit=lambda: (state_dir / "session.json").write_text(
                json.dumps({"session_id": "s-gap", "cwd": str(tmp_path)}), encoding="utf-8"
            ),
        )
        # Trigger flood and detach without acking so ring buffer (max 16) evicts seq 1..44.
        client.send({"jsonrpc": "2.0", "id": 1, "method": "flood", "params": {}})
        client.detach(ack_cursor=False)

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            snap = broker.inspect(process_id=proc_id)
            if snap and int(snap["min_seq"]) > 10:
                break
            time.sleep(0.02)
        snap = broker.inspect(process_id=proc_id)
        assert snap is not None and int(snap["min_seq"]) > 10

        # Case 1: Reattach detects irrecoverable gap immediately as BrokerBufferGapError.
        adapter = Adapter()
        adapter.host = SimpleNamespace(handle_request=lambda *_a: {}, close=lambda: None)
        request = SimpleNamespace(state_dir=state_dir, cwd=str(tmp_path), cancel_source=None)
        events = HarnessEvents("acp_agent", "codex", None)
        with pytest.raises(BrokerBufferGapError) as exc_info:
            try_attach_broker_acp_session(
                adapter,
                broker,
                snap,
                target_id="codex_acp",
                selections={},
                sig_hash="sig-gap",
                request=request,
                events=events,
                startup_updates=[],
            )
        assert isinstance(exc_info.value, BrokerStreamDisconnectedError)
        assert adapter.owned_broker_process_id == proc_id
        assert adapter.owned_broker_generation is not None

        # Case 2: If a newer control plane steals writer ownership before retire runs,
        # retire_desynchronized_broker_process MUST raise BrokerStaleWriterError and NOT kill the child.
        stale_gen = adapter.owned_broker_generation
        claimed_by_other = broker.claim_writer(process_id=proc_id, expected_generation=stale_gen, claim_id="other-owner")
        with pytest.raises(BrokerStaleWriterError):
            retire_desynchronized_broker_process(
                adapter,
                broker,
                process_id=proc_id,
                reason=exc_info.value,
            )
        still_alive = broker.inspect(process_id=proc_id)
        assert still_alive is not None and still_alive["alive"] is True

        # Case 3: The rightful writer owner retires the desynchronized child cleanly.
        owner_adapter = Adapter()
        owner_adapter.owned_broker_process_id = proc_id
        owner_adapter.owned_broker_generation = int(claimed_by_other["writer_generation"])
        retire_desynchronized_broker_process(
            owner_adapter,
            broker,
            process_id=proc_id,
            reason=exc_info.value,
        )
        assert broker.inspect(process_id=proc_id) is None
        assert owner_adapter.owned_broker_process_id == ""
        assert owner_adapter.owned_broker_generation is None
    finally:
        _stop_test_broker(server, thread)
