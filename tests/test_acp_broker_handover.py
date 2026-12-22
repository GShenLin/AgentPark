"""Adversarial handover regression tests for ACP Broker attach, stale writers, tools, eviction, and permissions."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from src.harness.acp_permission import NodePermission
from src.harness.acp_targets import TARGETS, Target
from src.harness.contracts import HarnessContext, HarnessDetachRequested, HarnessTurnError
from src.harness.events import HarnessEvents
from src.harness.process_manager import HarnessProcesses
from src.process_broker import BrokerStaleWriterError, ProcessBrokerClient, shutdown_workspace_process_broker
from tests.test_process_broker import pid_is_alive, wait_until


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


def _write_fake_acp(path: Path) -> None:
    path.write_text(
        """
import json, os, sys, time

init_count = 0
session_count = 0
turn_count = 0

for raw in sys.stdin:
    req = json.loads(raw)
    req_id = req.get("id")
    method = req.get("method")
    if method == "session/cancel":
        continue
    if method == "initialize":
        init_count += 1
        print(json.dumps({
            "jsonrpc": "2.0", "id": req_id,
            "result": {"protocolVersion": 1, "agentCapabilities": {"promptCapabilities": {}}},
        }), flush=True)
    elif method in ("session/new", "session/resume"):
        session_count += 1
        print(json.dumps({
            "jsonrpc": "2.0", "id": req_id,
            "result": {"sessionId": "sid-live-1"},
        }), flush=True)
    elif method == "session/prompt":
        turn_count += 1
        blocks = req.get("params", {}).get("prompt") or []
        text = blocks[0].get("text", "") if blocks else ""
        if "slow-old" in text:
            time.sleep(0.4)
            reply_text = f"OLD:{os.getpid()}:{req_id}"
        elif "tool-detach" in text:
            print(json.dumps({
                "jsonrpc": "2.0", "method": "session/update",
                "params": {
                    "sessionId": "sid-live-1",
                    "update": {"sessionUpdate": "tool_call", "toolCallId": "tool-T", "title": "run_command", "status": "in_progress"},
                },
            }), flush=True)
            time.sleep(0.35)
            print(json.dumps({
                "jsonrpc": "2.0", "method": "session/update",
                "params": {
                    "sessionId": "sid-live-1",
                    "update": {"sessionUpdate": "tool_call_update", "toolCallId": "tool-T", "status": "completed"},
                },
            }), flush=True)
            reply_text = f"TOOL_DONE:{os.getpid()}:{req_id}"
        elif "daemon-404" in text:
            print(json.dumps({
                "jsonrpc": "2.0", "method": "session/update",
                "params": {
                    "sessionId": "sid-live-1",
                    "update": {
                        "sessionUpdate": "tool_call", "toolCallId": "bg-1", "title": "run_command",
                        "status": "in_progress", "rawInput": {"CommandLine": "Start-Process UE", "IsDaemon": True},
                    },
                },
            }), flush=True)
            reply_text = "⚠ NOT_FOUND (code 404): Requested entity was not found."
        elif "finish-daemon" in text:
            print(json.dumps({
                "jsonrpc": "2.0", "method": "session/update",
                "params": {
                    "sessionId": "sid-live-1",
                    "update": {"sessionUpdate": "tool_call_update", "toolCallId": "bg-1", "status": "completed"},
                },
            }), flush=True)
            reply_text = json.dumps({"pid": os.getpid(), "bg_finished": True})
        elif "trigger-404-tool" in text:
            print(json.dumps({
                "jsonrpc": "2.0", "method": "session/update",
                "params": {
                    "sessionId": "sid-live-1",
                    "update": {"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "work", "status": "in_progress"},
                },
            }), flush=True)
            reply_text = "⚠ NOT_FOUND (code 404): Requested entity was not found."
        elif "trigger-404" in text:
            reply_text = "⚠ NOT_FOUND (code 404): Requested entity was not found."
        else:
            reply_text = json.dumps({
                "pid": os.getpid(),
                "req_id": req_id,
                "init_count": init_count,
                "session_count": session_count,
                "turn_count": turn_count,
                "prompt": text,
            })
        print(json.dumps({
            "jsonrpc": "2.0", "method": "session/update",
            "params": {
                "sessionId": "sid-live-1",
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply_text}},
            },
        }), flush=True)
        print(json.dumps({
            "jsonrpc": "2.0", "id": req_id,
            "result": {"stopReason": "end_turn"},
        }), flush=True)
""",
        encoding="utf-8",
    )


def _setup_acp_node(root: Path, fake_acp: Path, monkeypatch: pytest.MonkeyPatch, name: str = "ACP Agent") -> tuple[Path, Path]:
    from src.harness import install_manager
    import src.harness.adapters.acp_agent as acp_adapter_module

    monkeypatch.setattr(install_manager, "get_workspace_root", lambda: str(root))
    monkeypatch.setattr(
        acp_adapter_module,
        "command_argv",
        lambda _installation: [sys.executable, "-u", str(fake_acp)],
    )
    monkeypatch.setitem(
        TARGETS,
        "antigravity",
        Target("antigravity", "Antigravity", (), yolo_args=()),
    )
    node_dir = root / "memories" / "default" / name
    node_dir.mkdir(parents=True, exist_ok=True)
    config_path = node_dir / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "node_id": name,
                "type_id": "acp_agent_node",
                "graph_id": "default",
                "working_path": str(root),
                "acp_config": {"target": "antigravity", "selections": {}},
                "approval_mode": "yolo",
                "instruction": "",
            }
        ),
        encoding="utf-8",
    )
    return node_dir, config_path


def test_b1_b2_inspect_to_claim_race_and_stale_manager_cannot_kill_new_owner(
    isolated_broker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, broker = isolated_broker
    fake_acp = tmp_path / "fake_acp_b1_b2.py"
    _write_fake_acp(fake_acp)
    node_dir, config_path = _setup_acp_node(root, fake_acp, monkeypatch)

    def make_ctx() -> HarnessContext:
        return HarnessContext(
            str(config_path),
            str(node_dir),
            {"graph_id": "default", "node_instance_id": "ACP Agent", "session_id": "default"},
        )

    manager_a = HarnessProcesses()
    manager_b = HarnessProcesses()
    try:
        res1 = json.loads(manager_a.execute("acp_agent", make_ctx(), "warmup").text)
        pid1 = int(res1["pid"])

        # Intercept manager_b's claim_writer so manager_a submits slow-old AFTER inspect() and BEFORE claim_writer()!
        orig_claim = ProcessBrokerClient.claim_writer
        injected = {"done": False}
        a_adapter = manager_a.peek_adapter(str(node_dir))
        assert a_adapter is not None

        def racing_claim(self, *args, **kwargs):
            if not injected["done"]:
                injected["done"] = True
                # Old owner A sends id=4 (slow-old) right before B claims!
                a_adapter.client.sequence += 1
                a_adapter.client.send_broker_rpc(
                    a_adapter.client.sequence,
                    "session/prompt",
                    {
                        "jsonrpc": "2.0",
                        "id": a_adapter.client.sequence,
                        "method": "session/prompt",
                        "params": {"sessionId": "sid-live-1", "prompt": [{"type": "text", "text": "slow-old"}]},
                    },
                )
            return orig_claim(self, *args, **kwargs)

        monkeypatch.setattr(ProcessBrokerClient, "claim_writer", racing_claim)

        # B MUST claim atomically, see A's id=4 slow-old in claim snapshot, settle it, and get fresh-new on id=5!
        res_b = json.loads(manager_b.execute("acp_agent", make_ctx(), "fresh-new").text)
        assert int(res_b["pid"]) == pid1
        assert res_b["prompt"] == "fresh-new"
        assert int(res_b["req_id"]) > int(res1["req_id"]) + 1

        # B2: Old owner A tries another turn -> gets BrokerStaleWriterError, detaches locally, NEVER kills B's process!
        with pytest.raises(BrokerStaleWriterError):
            manager_a.execute("acp_agent", make_ctx(), "stale-attempt")
        assert pid_is_alive(pid1)
        assert len(broker.list_processes()) == 1

        res_b2 = json.loads(manager_b.execute("acp_agent", make_ctx(), "still-alive").text)
        assert int(res_b2["pid"]) == pid1
        assert res_b2["prompt"] == "still-alive"
    finally:
        manager_b.stop_under(str(node_dir))
        manager_a.close_all()

    assert wait_until(lambda: not pid_is_alive(pid1), timeout=8.0)


def test_h1_h2_detach_during_active_tool_and_daemon_404_and_corrupt_session_preserve_tree(
    isolated_broker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, broker = isolated_broker
    fake_acp = tmp_path / "fake_acp_tools.py"
    _write_fake_acp(fake_acp)
    node_dir, config_path = _setup_acp_node(root, fake_acp, monkeypatch)

    def make_ctx() -> HarnessContext:
        return HarnessContext(
            str(config_path),
            str(node_dir),
            {"graph_id": "default", "node_instance_id": "ACP Agent", "session_id": "default"},
        )

    manager1 = HarnessProcesses()
    try:
        res1 = json.loads(manager1.execute("acp_agent", make_ctx(), "warmup").text)
        pid1 = int(res1["pid"])

        # H2: IsDaemon=true background tool + 404 preserves process AND persists pending bg tool for next turn!
        with pytest.raises(HarnessTurnError, match="NOT_FOUND"):
            manager1.execute("acp_agent", make_ctx(), "daemon-404")
        assert pid_is_alive(pid1)
        res_bg = json.loads(manager1.execute("acp_agent", make_ctx(), "finish-daemon").text)
        assert int(res_bg["pid"]) == pid1 and res_bg["bg_finished"] is True

        # H1: Detach mid-turn right after tool-T starts -> tool-T persisted, reattach handles its completion cleanly!
        errors: list[BaseException] = []
        worker = threading.Thread(target=lambda: _capture(lambda: manager1.execute("acp_agent", make_ctx(), "tool-detach"), errors))
        worker.start()
        assert wait_until(lambda: manager1.status(str(node_dir))["state"] == "running", timeout=5.0)
        time.sleep(0.1)
        manager1.detach_all()
        worker.join(timeout=5.0)
        assert errors and isinstance(errors[0], HarnessDetachRequested)
        assert pid_is_alive(pid1)

        manager2 = HarnessProcesses()
        try:
            res_after = json.loads(manager2.execute("acp_agent", make_ctx(), "after-detach-ok").text)
            assert int(res_after["pid"]) == pid1
            assert res_after["prompt"] == "after-detach-ok"

            # H1: Corrupt session.json on a live Broker process raises explicit error WITHOUT killing the live process!
            manager2.detach_all()
            state_dir = next((node_dir / ".harness" / "acp_agent" / "antigravity").glob("*/session.json"))
            orig_json = state_dir.read_text(encoding="utf-8")
            state_dir.write_text("{corrupt", encoding="utf-8")
            manager3 = HarnessProcesses()
            with pytest.raises(RuntimeError, match="failed reading"):
                manager3.execute("acp_agent", make_ctx(), "should-not-kill")
            assert pid_is_alive(pid1)
            assert len(broker.list_processes()) == 1
            state_dir.write_text(orig_json, encoding="utf-8")
            manager3.stop_under(str(node_dir))
        finally:
            manager2.close_all()
    finally:
        manager1.close_all()

    assert wait_until(lambda: not pid_is_alive(pid1), timeout=8.0)


def test_h3_eviction_never_kills_busy_unattached_broker_session(
    isolated_broker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, broker = isolated_broker
    fake_acp = tmp_path / "fake_acp_evict.py"
    _write_fake_acp(fake_acp)
    node_dir, config_path = _setup_acp_node(root, fake_acp, monkeypatch)

    sessions = []
    for idx in range(7):
        sdir = node_dir / "sessions" / f"s{idx}"
        sdir.mkdir(parents=True)
        sessions.append((f"s{idx}", sdir))

    def ctx_for(sid: str, sdir: Path) -> HarnessContext:
        return HarnessContext(
            str(config_path),
            str(sdir),
            {"graph_id": "default", "node_instance_id": "ACP Agent", "session_id": sid},
        )

    manager1 = HarnessProcesses()
    try:
        pids: list[int] = []
        for sid, sdir in sessions[:6]:
            res = json.loads(manager1.execute("acp_agent", ctx_for(sid, sdir), "hi").text)
            pids.append(int(res["pid"]))

        # Put oldest session s0 into an active inflight turn, then detach_all()!
        errors: list[BaseException] = []
        worker = threading.Thread(
            target=lambda: _capture(lambda: manager1.execute("acp_agent", ctx_for(*sessions[0]), "slow-old"), errors)
        )
        worker.start()
        assert wait_until(lambda: manager1.status(str(sessions[0][1]))["state"] == "running", timeout=5.0)
        time.sleep(0.06)
        manager1.detach_all()
        worker.join(timeout=5.0)
        assert pid_is_alive(pids[0])

        # Fresh server sees s0 as "running" (not ready) and starting s6 MUST evict idle s1, NOT busy s0!
        manager2 = HarnessProcesses()
        try:
            assert manager2.status(str(sessions[0][1]))["state"] == "running"
            manager2.execute("acp_agent", ctx_for(*sessions[6]), "seventh")
            assert pid_is_alive(pids[0])
            assert wait_until(lambda: not pid_is_alive(pids[1]), timeout=8.0)
        finally:
            manager2.stop_under(str(node_dir))
    finally:
        manager1.close_all()


def test_h5_permission_wait_unblocks_immediately_on_detach_signal(monkeypatch: pytest.MonkeyPatch):
    from src.harness import acp_permission as perm_mod

    closed_ids: list[str] = []

    def _fake_item(status: str = "pending") -> dict:
        return {
            "id": "int-1",
            "status": status,
            "schema": {"kind": "acp_permission", "title": "ACP 工具审批", "description": "test"},
            "agent": {"graph_id": "default", "node_id": "ACP Agent", "node_name": "ACP Agent"},
        }

    monkeypatch.setattr(perm_mod, "create_node_interaction", lambda **kw: _fake_item("pending"))
    monkeypatch.setattr(perm_mod, "read_interaction_request", lambda _id: _fake_item("pending"))
    monkeypatch.setattr(
        perm_mod,
        "close_pending_interaction",
        lambda iid, reason, status="cancelled": (closed_ids.append(iid), _fake_item(status))[1],
    )

    detach = threading.Event()
    timer = threading.Timer(0.1, detach.set)
    timer.start()
    req = SimpleNamespace(
        cancel_source=None,
        acp_config=("antigravity", {}),
        cwd=".",
        graph_id="default",
        node_instance_id="ACP Agent",
    )
    events = HarnessEvents("acp_agent", "acp:native", None)
    perm = NodePermission(req, events, alive=lambda: True, detach_source=detach)
    started = time.monotonic()
    try:
        with pytest.raises(HarnessDetachRequested):
            perm({"toolCallId": "c1", "title": "run"}, interrupted=lambda: False)
        assert time.monotonic() - started < 2.0
        assert closed_ids == ["int-1"]
    finally:
        timer.cancel()


def _capture(fn, errors: list[BaseException]) -> None:
    try:
        fn()
    except BaseException as exc:
        errors.append(exc)
