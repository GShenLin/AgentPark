"""Tests for P2 (ACP multi-session multiplexing), P0 (Broker idle reaper + group release), and P1 (process API)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from nodes.acp_agent_node import Node as AcpNode
from src.harness.acp_mux_pool import AcpSharedProcessPool
from src.harness.adapters import acp_agent as acp_agent_mod
from src.harness.contracts import HarnessContext, HarnessDetachRequested, HarnessResult
from src.harness.events import HarnessEvents
from src.harness.process_manager import HarnessProcesses
from src.process_broker.client import ProcessBrokerClient
from src.process_broker.daemon import ProcessBrokerServer
from src.web_backend.harness_api import HarnessApiDomain


_MULTIPLEX_FAKE_ACP_SCRIPT = r"""
import json, sys, threading, time

lock = threading.Lock()
init_count = 0
sessions = {}
next_sid = 0

def emit(obj):
    with lock:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()

def handle_prompt(req_id, sid, text):
    if text.startswith("slow:"):
        tag = text.split(":", 1)[1]
        for i in range(3):
            time.sleep(0.03)
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": f"{tag}-{i};"},
                    },
                },
            })
        emit({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
        return
    if text.startswith("readfile:"):
        target_path = text.split(":", 1)[1]
        rev_id = f"rev-{req_id}"
        ev = threading.Event()
        box = {}
        pending_reverse[rev_id] = (ev, box)
        emit({
            "jsonrpc": "2.0",
            "id": rev_id,
            "method": "fs/read_text_file",
            "params": {"sessionId": sid, "path": target_path},
        })
        ev.wait(timeout=10.0)
        content = (box.get("msg") or {}).get("result", {}).get("content", "ERR")
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"FILE:{content}"},
                },
            },
        })
        emit({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
        return
    emit({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": f"echo:{sid}:{text}:inits={init_count}"},
            },
        },
    })
    emit({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})

pending_reverse = {}

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    if "method" not in msg and "id" in msg and msg["id"] in pending_reverse:
        ev, box = pending_reverse.pop(msg["id"])
        box["msg"] = msg
        ev.set()
        continue
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}
    if method == "initialize":
        init_count += 1
        emit({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": 1,
                "agentCapabilities": {
                    "loadSession": True,
                    "sessionCapabilities": {"resume": {}, "close": {}},
                },
            },
        })
    elif method == "session/new":
        next_sid += 1
        sid = f"mux-sid-{next_sid}"
        sessions[sid] = {"cwd": params.get("cwd"), "open": True}
        emit({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": sid}})
    elif method == "session/resume":
        sid = params["sessionId"]
        sessions[sid] = {"cwd": params.get("cwd"), "open": True}
        emit({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": sid}})
    elif method == "session/close":
        sid = params["sessionId"]
        if sid in sessions:
            sessions[sid]["open"] = False
        emit({"jsonrpc": "2.0", "id": req_id, "result": {"closed": sid}})
    elif method == "session/prompt":
        sid = params["sessionId"]
        prompt = params.get("prompt") or []
        text = prompt[0].get("text", "") if prompt else ""
        threading.Thread(target=handle_prompt, args=(req_id, sid, text), daemon=True).start()
"""


def _start_test_broker(
    tmp_path: Path,
    *,
    idle_attached_ttl: float = 900.0,
    idle_unattached_ttl: float = 180.0,
    reaper_interval: float = 0.0,
) -> tuple[ProcessBrokerServer, threading.Thread, ProcessBrokerClient]:
    server = ProcessBrokerServer(
        str(tmp_path),
        idle_attached_ttl=idle_attached_ttl,
        idle_unattached_ttl=idle_unattached_ttl,
        reaper_interval=reaper_interval,
    )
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


def _make_acp_request(tmp_path: Path, *, node_id: str, session_id: str, cwd: Path) -> SimpleNamespace:
    state_dir = tmp_path / node_id / session_id / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        cwd=str(cwd),
        state_dir=state_dir,
        cancel_source=None,
        remote_enabled=False,
        graph_id="default",
        node_instance_id=node_id,
        session_id=session_id,
        instruction="",
        approval_mode="yolo",
        group_graph_dir="",
        group_id="",
        active_group_dispatch_id="",
        access_role="developer",
        connect_agentpark_mcp=False,
        mcp_servers=(),
    )


def test_acp_mux_shares_one_os_process_across_nodes_and_concurrent_turns(tmp_path: Path, monkeypatch):
    """Two nodes/sessions share ONE OS process, run concurrent prompts + reverse-RPCs, and close independently."""
    import src.harness.acp_mux_pool as mux_pool_mod
    import src.harness.install_manager as install_mod

    server, thread, broker = _start_test_broker(tmp_path)
    pool = AcpSharedProcessPool()
    monkeypatch.setattr(AcpSharedProcessPool, "_instance", pool)
    monkeypatch.setattr(mux_pool_mod, "get_workspace_process_broker", lambda: broker)
    monkeypatch.setattr(mux_pool_mod, "resolve_broker_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(acp_agent_mod, "build_acp_mcp_servers", lambda _req, **_kw: [])
    monkeypatch.setattr(install_mod, "get_workspace_root", lambda: str(tmp_path))

    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    (ws_a / "hello.txt").write_text("from-workspace-A", encoding="utf-8")

    argv = [sys.executable, "-u", "-c", _MULTIPLEX_FAKE_ACP_SCRIPT]
    req_a = _make_acp_request(tmp_path, node_id="Antigravity1", session_id="sess-a", cwd=ws_a)
    req_b = _make_acp_request(tmp_path, node_id="MF_Antigravity1", session_id="sess-b", cwd=ws_b)

    adapter_a = acp_agent_mod.Adapter()
    adapter_b = acp_agent_mod.Adapter()
    try:
        adapter_a._pending_context = SimpleNamespace(node_directory=str(req_a.state_dir.parent), values={})
        adapter_b._pending_context = SimpleNamespace(node_directory=str(req_b.state_dir.parent), values={})

        adapter_a.open(req_a, argv, {}, ("antigravity", {}), HarnessEvents("acp_agent", "antigravity", None))
        adapter_b.open(req_b, argv, {}, ("antigravity", {}), HarnessEvents("acp_agent", "antigravity", None))

        # Both sessions share the EXACT same underlying Broker process and OS PID.
        assert adapter_a.client.shared is adapter_b.client.shared
        broker_procs = broker.list_processes()
        assert len(broker_procs) == 1
        assert broker_procs[0]["metadata"]["acp_shared"] is True
        assert adapter_a.session_id != adapter_b.session_id

        # Run concurrent prompts across both sessions on the shared process.
        results: dict[str, str] = {}
        errors: list[BaseException] = []

        def run_a():
            try:
                res = adapter_a.turn("slow:ALPHA", req_a, HarnessEvents("acp_agent", "antigravity", None))
                results["a"] = res.text
            except BaseException as exc:
                errors.append(exc)

        def run_b():
            try:
                res = adapter_b.turn("slow:BETA", req_b, HarnessEvents("acp_agent", "antigravity", None))
                results["b"] = res.text
            except BaseException as exc:
                errors.append(exc)

        ta = threading.Thread(target=run_a)
        tb = threading.Thread(target=run_b)
        ta.start()
        tb.start()
        ta.join(timeout=10.0)
        tb.join(timeout=10.0)
        assert not errors
        assert results["a"] == "ALPHA-0;ALPHA-1;ALPHA-2;"
        assert results["b"] == "BETA-0;BETA-1;BETA-2;"

        # Reverse-RPC (fs/read_text_file) routes to Session A's workspace host.
        res_file = adapter_a.turn(
            f"readfile:{ws_a / 'hello.txt'}",
            req_a,
            HarnessEvents("acp_agent", "antigravity", None),
        )
        assert res_file.text == "FILE:from-workspace-A"

        # Closing Session A must NOT kill the shared process or disrupt Session B.
        adapter_a.close()
        assert not adapter_a.is_alive()
        assert adapter_b.is_alive()
        assert len(broker.list_processes()) == 1

        res_b2 = adapter_b.turn("still-alive", req_b, HarnessEvents("acp_agent", "antigravity", None))
        assert "echo:" in res_b2.text and "still-alive" in res_b2.text and "inits=1" in res_b2.text
    finally:
        adapter_a.close()
        adapter_b.close()
        pool.close_all()
        _stop_test_broker(server, thread)


def test_acp_mux_reattaches_shared_broker_process_across_server_restart(tmp_path: Path, monkeypatch):
    """Detaching on server shutdown preserves the shared Broker process and reattaches without re-initializing."""
    import src.harness.acp_mux_pool as mux_pool_mod
    import src.harness.install_manager as install_mod

    server, thread, broker = _start_test_broker(tmp_path)
    pool1 = AcpSharedProcessPool()
    monkeypatch.setattr(AcpSharedProcessPool, "_instance", pool1)
    monkeypatch.setattr(mux_pool_mod, "get_workspace_process_broker", lambda: broker)
    monkeypatch.setattr(mux_pool_mod, "resolve_broker_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(acp_agent_mod, "build_acp_mcp_servers", lambda _req, **_kw: [])
    monkeypatch.setattr(install_mod, "get_workspace_root", lambda: str(tmp_path))

    ws = tmp_path / "ws"
    ws.mkdir()
    argv = [sys.executable, "-u", "-c", _MULTIPLEX_FAKE_ACP_SCRIPT]
    req = _make_acp_request(tmp_path, node_id="Antigravity1", session_id="sess-handover", cwd=ws)

    adapter1 = acp_agent_mod.Adapter()
    adapter2 = acp_agent_mod.Adapter()
    pool2 = AcpSharedProcessPool()
    try:
        adapter1._pending_context = SimpleNamespace(node_directory=str(req.state_dir.parent), values={})
        adapter1.open(req, argv, {}, ("antigravity", {}), HarnessEvents("acp_agent", "antigravity", None))
        proc_id_before = adapter1.client.broker_process_id
        orig_sid = adapter1.session_id
        r1 = adapter1.turn("before-restart", req, HarnessEvents("acp_agent", "antigravity", None))
        assert "inits=1" in r1.text

        # Simulate graceful server shutdown: detach session and pool without killing Broker child.
        adapter1.detach(ack_cursor=True)
        pool1.detach_all()
        assert len(broker.list_processes()) == 1
        assert broker.list_processes()[0]["alive"] is True

        # Simulate freshly restarted control plane with empty pool.
        monkeypatch.setattr(AcpSharedProcessPool, "_instance", pool2)
        adapter2._pending_context = SimpleNamespace(node_directory=str(req.state_dir.parent), values={})
        adapter2.open(req, argv, {}, ("antigravity", {}), HarnessEvents("acp_agent", "antigravity", None))

        assert adapter2.client.broker_process_id == proc_id_before
        assert adapter2.session_id == orig_sid
        r2 = adapter2.turn("after-restart", req, HarnessEvents("acp_agent", "antigravity", None))
        assert "after-restart" in r2.text
        assert "inits=1" in r2.text
    finally:
        adapter2.close()
        pool1.close_all()
        pool2.close_all()
        _stop_test_broker(server, thread)


def test_broker_idle_reaper_reaps_unattached_then_attached_and_spares_busy(tmp_path: Path):
    """P0: Broker idle reaper reaps unattached idle faster than attached idle, and never reaps busy children."""
    server, thread, broker = _start_test_broker(
        tmp_path,
        idle_unattached_ttl=0.15,
        idle_attached_ttl=0.45,
        reaper_interval=0.05,
    )
    sleeper = [sys.executable, "-u", "-c", "import sys; sys.stdin.read()"]
    sub_attached = None
    try:
        p_unattached = broker.spawn(
            process_key="idle-unattached",
            argv=sleeper,
            cwd=str(tmp_path),
            metadata={"harness_id": "acp_agent", "installation": "antigravity", "acp_ready": True},
        )
        p_attached = broker.spawn(
            process_key="idle-attached",
            argv=sleeper,
            cwd=str(tmp_path),
            metadata={"harness_id": "acp_agent", "installation": "antigravity", "acp_ready": True},
        )
        p_busy = broker.spawn(
            process_key="busy-proc",
            argv=sleeper,
            cwd=str(tmp_path),
            metadata={"harness_id": "acp_agent", "installation": "antigravity", "acp_ready": True},
        )
        sub_attached = broker.subscribe(process_id=p_attached["process_id"], after_seq=0, writer_generation=1)
        broker.send_rpc(
            process_id=p_busy["process_id"],
            request_id=1,
            method="session/prompt",
            data='{"jsonrpc":"2.0","id":1,"method":"session/prompt"}\n',
            writer_generation=1,
        )

        # Wait for unattached idle process to be reaped while attached & busy remain alive.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if broker.inspect(process_id=p_unattached["process_id"]) is None:
                break
            time.sleep(0.03)
        assert broker.inspect(process_id=p_unattached["process_id"]) is None
        assert broker.inspect(process_id=p_busy["process_id"])["alive"] is True

        # Wait for attached idle process to be reaped after idle_attached_ttl, while busy stays alive.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if broker.inspect(process_id=p_attached["process_id"]) is None:
                break
            time.sleep(0.03)
        assert broker.inspect(process_id=p_attached["process_id"]) is None
        assert broker.inspect(process_id=p_busy["process_id"])["alive"] is True
    finally:
        if sub_attached is not None:
            sub_attached.close()
        _stop_test_broker(server, thread)


def test_group_one_shot_acp_session_releases_after_turn_but_not_on_detach(tmp_path: Path, monkeypatch):
    """P0: Group task/feedback/help ACP sessions forget on turn completion, preserve on detach, spare user sessions."""
    node_dir = tmp_path / "graphs" / "default" / "ACP Agent"
    node_dir.mkdir(parents=True)
    config_path = node_dir / "config.json"
    config_path.write_text(
        json.dumps({"node_id": "ACP Agent", "type_id": "acp_agent_node", "acp_config": {"target": "antigravity", "selections": {}}}),
        encoding="utf-8",
    )

    forgotten: list[Path] = []
    raise_detach = False

    class _FakeManager:
        def execute(self, _hid, _ctx, _text):
            if raise_detach:
                raise HarnessDetachRequested("server restarting")
            return HarnessResult(text="done", metadata={})

        def forget(self, directory):
            forgotten.append(Path(directory).resolve())

    monkeypatch.setattr(HarnessProcesses, "instance", classmethod(lambda cls: _FakeManager()))
    node = AcpNode()

    # 1. Normal user session stays resident (not forgotten).
    s_user = node_dir / "sessions" / ("1" * 32)
    s_user.mkdir(parents=True)
    node.on_input({"role": "user", "text": "hi"}, {
        "node_config_path": str(config_path),
        "session_id": "1" * 32,
        "memory_path": str(s_user / "memory.md"),
        "messages_path": str(s_user / "messages.jsonl"),
        "source": "user",
    })
    assert forgotten == []

    # 2. Group feedback / help / task sessions are released after turn completion.
    for idx, src in enumerate(("group_task_feedback", "group_task_help", "group_task"), start=2):
        s_grp = node_dir / "sessions" / (str(idx) * 32)
        s_grp.mkdir(parents=True)
        node.on_input({"role": "user", "text": f"msg-{src}"}, {
            "node_config_path": str(config_path),
            "session_id": str(idx) * 32,
            "memory_path": str(s_grp / "memory.md"),
            "messages_path": str(s_grp / "messages.jsonl"),
            "source": src,
        })
        assert s_grp.resolve() in forgotten

    # 3. Detach during group task must NOT forget (preserves Broker handover across restart).
    forgotten.clear()
    raise_detach = True
    s_det = node_dir / "sessions" / ("9" * 32)
    s_det.mkdir(parents=True)
    with pytest.raises(HarnessDetachRequested):
        node.on_input({"role": "user", "text": "in-flight"}, {
            "node_config_path": str(config_path),
            "session_id": "9" * 32,
            "memory_path": str(s_det / "memory.md"),
            "messages_path": str(s_det / "messages.jsonl"),
            "source": "group_task",
        })
    assert forgotten == []


def test_process_api_lists_shared_process_stops_targeted_and_cleans_idle(tmp_path: Path, monkeypatch):
    """P1: HarnessProcesses.list exposes shared process + sessions, stop_process & cleanup-idle endpoints work."""
    node_dir = tmp_path / "memories" / "default" / "Antigravity1"
    sess_dir = node_dir / "sessions" / ("a" * 32)
    sess_dir.mkdir(parents=True)
    config_path = node_dir / "config.json"
    config_path.write_text(json.dumps({"type_id": "acp_agent_node"}), encoding="utf-8")

    calls: list[tuple] = []

    class _StubManager:
        def __init__(self):
            self.rows = [
                {
                    "harness_id": "antigravity",
                    "graph_id": "shared",
                    "node_id": "antigravity",
                    "state": "ready",
                    "error": "",
                    "pid": 4242,
                    "process_id": "proc-shared-1",
                    "shared": True,
                    "attached": True,
                    "idle_seconds": 120,
                    "sessions": [
                        {
                            "graph_id": "default",
                            "node_id": "Antigravity1",
                            "session_id": "a" * 32,
                            "session_title": "Main Chat",
                            "state": "ready",
                            "idle_seconds": 120,
                        }
                    ],
                }
            ]

        def list(self, hid):
            return list(self.rows)

        def stop(self, directory):
            calls.append(("stop_dir", Path(directory).resolve()))
            self.rows[0]["sessions"] = []

        def stop_under(self, directory):
            calls.append(("stop_under", Path(directory).resolve()))

        def stop_process_by_id(self, pid):
            calls.append(("stop_id", pid))
            self.rows = [r for r in self.rows if r["process_id"] != pid]
            return True

        def cleanup_idle(self, hid):
            calls.append(("cleanup_idle", hid))
            n = len(self.rows)
            self.rows = []
            return n

    manager = _StubManager()
    monkeypatch.setattr(HarnessProcesses, "instance", classmethod(lambda cls: manager))
    graph = SimpleNamespace(
        _sanitize_graph_id=lambda g: g or "default",
        _resolve_existing_node_id=lambda g, n: n if n == "Antigravity1" else (_ for _ in ()).throw(HTTPException(404)),
        _node_config_path=lambda n, g: str(config_path),
    )
    domain = HarnessApiDomain(SimpleNamespace(graph_runtime=graph))
    app = FastAPI()
    app.get("/api/harnesses/{harness_id}/processes")(domain.list_processes)
    app.post("/api/harnesses/{harness_id}/processes/stop")(domain.stop_process)
    app.post("/api/harnesses/{harness_id}/processes/cleanup-idle")(domain.cleanup_idle_processes)

    client = TestClient(app, client=("127.0.0.1", 12345))
    listed = client.get("/api/harnesses/antigravity/processes")
    assert listed.status_code == 200
    assert len(listed.json()["processes"]) == 1
    assert listed.json()["processes"][0]["shared"] is True
    assert listed.json()["processes"][0]["sessions"][0]["session_title"] == "Main Chat"

    # Stop a single session inside the shared process (does NOT kill the whole node/shared process).
    stop_sess = client.post(
        "/api/harnesses/antigravity/processes/stop",
        json={"graph_id": "default", "node_id": "Antigravity1", "session_id": "a" * 32},
    )
    assert stop_sess.status_code == 200
    assert ("stop_dir", sess_dir.resolve()) in calls
    assert stop_sess.json()["processes"][0]["sessions"] == []

    # Cleanup idle closes the remaining idle shared process.
    cleaned = client.post("/api/harnesses/antigravity/processes/cleanup-idle")
    assert cleaned.status_code == 200
    assert cleaned.json()["closed_count"] == 1
    assert cleaned.json()["processes"] == []


def test_broker_idle_reap_transitions_shared_mux_sessions_to_stopped_without_zombie_errors(
    tmp_path: Path, monkeypatch
):
    """Broker idle reap marks EOF with close_reason='idle_reap' so HarnessProcesses clears entries to stopped."""
    import src.harness.acp_mux_pool as mux_pool_mod
    import src.harness.broker_coordinator as broker_coord_mod
    import src.harness.install_manager as install_mod
    from src.harness.file_lock import file_lease

    server, thread, broker = _start_test_broker(
        tmp_path,
        idle_attached_ttl=0.25,
        idle_unattached_ttl=0.15,
        reaper_interval=0.05,
    )
    pool = AcpSharedProcessPool()
    manager = HarnessProcesses()
    monkeypatch.setattr(AcpSharedProcessPool, "_instance", pool)
    monkeypatch.setattr(HarnessProcesses, "_instance", manager)
    monkeypatch.setattr(mux_pool_mod, "get_workspace_process_broker", lambda: broker)
    monkeypatch.setattr(mux_pool_mod, "resolve_broker_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(broker_coord_mod, "peek_running_process_broker", lambda **_kw: broker)
    monkeypatch.setattr(acp_agent_mod, "build_acp_mcp_servers", lambda _req, **_kw: [])
    monkeypatch.setattr(install_mod, "get_workspace_root", lambda: str(tmp_path))

    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    argv = [sys.executable, "-u", "-c", _MULTIPLEX_FAKE_ACP_SCRIPT]

    def make_node_ctx(node_id: str, session_id: str, ws: Path) -> HarnessContext:
        node_dir = tmp_path / "memories" / "default" / node_id
        sess_dir = node_dir / "sessions" / session_id
        sess_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = node_dir / "config.json"
        cfg_path.write_text(
            json.dumps({
                "node_id": node_id,
                "type_id": "acp_agent_node",
                "working_path": str(ws),
                "acp_config": {"target": "antigravity", "selections": {}},
            }),
            encoding="utf-8",
        )
        return HarnessContext(
            str(cfg_path),
            str(sess_dir),
            {
                "graph_id": "default",
                "node_instance_id": node_id,
                "session_id": session_id,
                "access_role": "developer",
            },
        )

    monkeypatch.setattr(
        acp_agent_mod.Adapter,
        "launch_config",
        lambda self, req, ctx: (argv, ("antigravity", {})),
    )

    ctx_a = make_node_ctx("Antigravity1", "a" * 32, ws_a)
    ctx_b = make_node_ctx("ACP Agent", "b" * 32, ws_b)
    try:
        res_a = manager.execute("acp_agent", ctx_a, "hello-a")
        res_b = manager.execute("acp_agent", ctx_b, "hello-b")
        assert "hello-a" in res_a.text and "hello-b" in res_b.text
        listed_before = manager.list("antigravity")
        assert len(listed_before) == 1 and listed_before[0]["shared"] is True
        assert len(listed_before[0]["sessions"]) == 2

        # Wait for Broker idle reaper to cleanly close the idle shared process.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if not broker.list_processes() and not pool.snapshot_processes("antigravity"):
                break
            time.sleep(0.05)
        assert not broker.list_processes()

        # Both sessions must reconcile cleanly to 'stopped' (NO zombie 'error' rows!).
        assert manager.status(ctx_a.node_directory) == {"state": "stopped", "error": ""}
        assert manager.status(ctx_b.node_directory) == {"state": "stopped", "error": ""}
        assert manager.status_tree(tmp_path / "memories" / "default" / "Antigravity1") == {"state": "stopped", "error": ""}
        assert manager.list("antigravity") == []

        # Installation lease must be released after idle reap (exclusive lock succeeds).
        lock_path = install_mod.install_root("antigravity").parent / "antigravity.lock"
        with file_lease(lock_path, exclusive=True):
            pass
    finally:
        manager.close_all()
        pool.close_all()
        _stop_test_broker(server, thread)


def test_cleanup_idle_clears_dead_multiplexed_error_entries_even_without_idle_shared_host(
    tmp_path: Path, monkeypatch
):
    """Dead/error multiplexed entries must be cleaned by cleanup_idle even when closed_shared == 0."""
    import src.harness.broker_coordinator as broker_coord_mod
    import src.harness.install_manager as install_mod
    import src.harness.process_manager as pm_mod
    from src.harness.file_lock import file_lease

    manager = HarnessProcesses()
    pool = AcpSharedProcessPool()
    monkeypatch.setattr(HarnessProcesses, "_instance", manager)
    monkeypatch.setattr(AcpSharedProcessPool, "_instance", pool)
    monkeypatch.setattr(broker_coord_mod, "peek_running_process_broker", lambda **_kw: None)
    monkeypatch.setattr(install_mod, "get_workspace_root", lambda: str(tmp_path))

    class _FakeDeadMuxClient:
        is_multiplexed = True
        broker_process_id = "dead-shared-1"
        expected_broker_exit = False
        shared = SimpleNamespace(pool_key="pool-dead-1")

        def __init__(self):
            self.alive = True

        def is_alive(self):
            return self.alive

        def close(self):
            self.alive = False

    class _FakeMuxAdapter:
        def __init__(self):
            self.client = _FakeDeadMuxClient()

        def prepare(self, context):
            self.client.alive = True

        def is_alive(self):
            return self.client.is_alive()

        def close(self, **_kw):
            self.client.close()

    monkeypatch.setattr(pm_mod, "create_adapter", lambda _hid: _FakeMuxAdapter())
    node_dir = tmp_path / "memories" / "default" / "Antigravity1"
    sess_dir = node_dir / "sessions" / ("c" * 32)
    sess_dir.mkdir(parents=True)
    cfg = node_dir / "config.json"
    cfg.write_text(json.dumps({"acp_config": {"target": "antigravity", "selections": {}}}), encoding="utf-8")
    ctx = HarnessContext(
        str(cfg),
        str(sess_dir),
        {"graph_id": "default", "node_instance_id": "Antigravity1", "session_id": "c" * 32},
    )

    manager.execute("acp_agent", ctx)
    entry = manager._entry("acp_agent", sess_dir)
    # Simulate an unexpected crash (expected_broker_exit=False).
    entry.adapter.client.alive = False
    status = manager.status(sess_dir)
    assert status["state"] == "error"
    assert "unexpectedly" in status["error"]
    # Even on unexpected crash, installation lease must not stay leaked.
    lock_path = install_mod.install_root("antigravity").parent / "antigravity.lock"
    with file_lease(lock_path, exclusive=True):
        pass

    assert len(manager.list("antigravity")) == 1
    # cleanup_idle for another harness must NOT touch antigravity.
    assert manager.cleanup_idle("codex_acp") == 0
    assert len(manager.list("antigravity")) == 1

    # cleanup_idle for antigravity clears the dead multiplexed error entry even though closed_shared == 0.
    assert manager.cleanup_idle("antigravity") == 1
    assert manager.list("antigravity") == []
    assert manager.status(sess_dir) == {"state": "stopped", "error": ""}
