"""Round-4 adversarial regression tests for persistent stale-writer fencing, atomic commit, eviction, and stream drop."""
from __future__ import annotations

import json
from pathlib import Path
import threading
import time

import pytest

from src.harness.acp_session_state import AcpSessionState
from src.harness.contracts import AcpStatePersistError, HarnessContext, HarnessDetachRequested, HarnessTurnError
from src.harness.process_manager import HarnessProcesses
from src.process_broker import (
    BrokerConflictError,
    BrokerStaleWriterError,
    ProcessBrokerClient,
    shutdown_workspace_process_broker,
)
from tests.test_acp_broker_handover import _capture, _setup_acp_node, _write_fake_acp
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


def test_b2_persistent_stale_fence_blocks_second_retry_and_config_mismatch_cannot_kill_new_owner(
    isolated_broker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, broker = isolated_broker
    fake_acp = tmp_path / "fake_acp_b2.py"
    _write_fake_acp(fake_acp)
    node_dir, config_path = _setup_acp_node(root, fake_acp, monkeypatch)

    def make_ctx(dispatch_id: str = "") -> HarnessContext:
        vals = {"graph_id": "default", "node_instance_id": "ACP Agent", "session_id": "default"}
        if dispatch_id:
            vals["active_group_dispatch_id"] = dispatch_id
        return HarnessContext(str(config_path), str(node_dir), vals)

    manager_a = HarnessProcesses()
    manager_b = HarnessProcesses()
    manager_c = HarnessProcesses()
    try:
        res1 = json.loads(manager_a.execute("acp_agent", make_ctx(), "warmup").text)
        pid1 = int(res1["pid"])

        # B claims ownership and completes a turn.
        res_b = json.loads(manager_b.execute("acp_agent", make_ctx(), "b-turn").text)
        assert int(res_b["pid"]) == pid1
        time.sleep(0.15)

        # A's 1st retry -> BrokerStaleWriterError.
        with pytest.raises(BrokerStaleWriterError):
            manager_a.execute("acp_agent", make_ctx(), "a-retry-1")
        # A's 2nd retry (same config) MUST STILL be fenced (never reclaim B's generation!).
        with pytest.raises(BrokerStaleWriterError):
            manager_a.execute("acp_agent", make_ctx(), "a-retry-2")
        # A's 3rd retry (different signature) MUST ALSO be fenced and never kill B!
        with pytest.raises(BrokerStaleWriterError):
            manager_a.execute("acp_agent", make_ctx(dispatch_id="disp-changed"), "a-retry-3")

        # Even a brand-new manager C with incompatible signature MUST NOT kill B while B is attached!
        with pytest.raises(BrokerConflictError):
            manager_c.execute("acp_agent", make_ctx(dispatch_id="disp-other"), "c-conflict")

        assert pid_is_alive(pid1)
        assert len(broker.list_processes()) == 1
        res_b2 = json.loads(manager_b.execute("acp_agent", make_ctx(), "b-still-owner").text)
        assert int(res_b2["pid"]) == pid1 and res_b2["prompt"] == "b-still-owner"
    finally:
        manager_b.stop_under(str(node_dir))
        manager_a.close_all()
        manager_c.close_all()

    assert wait_until(lambda: not pid_is_alive(pid1), timeout=8.0)


def test_h1_h2_save_failure_does_not_advance_broker_and_daemon_persists_before_commit(
    isolated_broker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, broker = isolated_broker
    fake_acp = tmp_path / "fake_acp_atomic.py"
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
        meta_path = next((node_dir / ".harness" / "acp_agent" / "antigravity").glob("*/session_meta.json"))
        session_path = meta_path.parent / "session.json"

        # H2: Verify session_meta.json ALREADY contains bg-1 BEFORE Broker commit_rpc runs!
        orig_commit = ProcessBrokerClient.commit_rpc
        disk_has_bg_before_commit = {"checked": False, "present": False}

        def checking_commit(self, *args, **kwargs):
            if meta_path.is_file():
                data = json.loads(meta_path.read_text(encoding="utf-8"))
                if "bg-1" in (data.get("pending_tools") or {}):
                    disk_has_bg_before_commit["present"] = True
                disk_has_bg_before_commit["checked"] = True
            return orig_commit(self, *args, **kwargs)

        monkeypatch.setattr(ProcessBrokerClient, "commit_rpc", checking_commit)
        with pytest.raises(HarnessTurnError, match="NOT_FOUND"):
            manager1.execute("acp_agent", make_ctx(), "daemon-404")
        monkeypatch.setattr(ProcessBrokerClient, "commit_rpc", orig_commit)
        assert disk_has_bg_before_commit["checked"] and disk_has_bg_before_commit["present"]

        res_bg = json.loads(manager1.execute("acp_agent", make_ctx(), "finish-daemon").text)
        assert int(res_bg["pid"]) == pid1 and res_bg["bg_finished"] is True

        # H1: Detach mid tool-detach -> fail AcpSessionState.save during manager2 reattach -> Broker NOT committed!
        errors: list[BaseException] = []
        worker = threading.Thread(target=lambda: _capture(lambda: manager1.execute("acp_agent", make_ctx(), "tool-detach"), errors))
        worker.start()
        assert wait_until(lambda: manager1.status(str(node_dir))["state"] == "running", timeout=5.0)
        time.sleep(0.1)
        manager1.detach_all()
        worker.join(timeout=5.0)
        assert errors and isinstance(errors[0], HarnessDetachRequested)

        before_snap = broker.list_processes()[0]
        acked_before = int(before_snap["rpc_acked_seq"])
        inflight_before = dict(before_snap["rpc_inflight"])
        assert inflight_before

        orig_save = AcpSessionState.save
        fail_once = {"failed": False}

        def flaky_save(self, state_dir):
            if not fail_once["failed"]:
                fail_once["failed"] = True
                raise OSError("Simulated disk full during reattach save")
            return orig_save(self, state_dir)

        monkeypatch.setattr(AcpSessionState, "save", flaky_save)
        manager2 = HarnessProcesses()
        try:
            with pytest.raises(AcpStatePersistError, match="Simulated disk full"):
                manager2.execute("acp_agent", make_ctx(), "should-fail-save")
            after_fail_snap = broker.list_processes()[0]
            assert int(after_fail_snap["rpc_acked_seq"]) == acked_before
            assert after_fail_snap["rpc_inflight"] == inflight_before
            assert pid_is_alive(pid1)

            # Retry now succeeds cleanly, settles tool-T, and trigger-404 preserves process!
            res_ok = json.loads(manager2.execute("acp_agent", make_ctx(), "retry-after-save-ok").text)
            assert int(res_ok["pid"]) == pid1
            with pytest.raises(HarnessTurnError, match="NOT_FOUND"):
                manager2.execute("acp_agent", make_ctx(), "trigger-404")
            assert pid_is_alive(pid1)

            # Empty session_meta.json and missing session.json MUST preserve live Broker tree!
            manager2.detach_all()
            orig_meta = meta_path.read_text(encoding="utf-8")
            meta_path.write_text("{}", encoding="utf-8")
            manager3 = HarnessProcesses()
            with pytest.raises(RuntimeError, match="empty or malformed"):
                manager3.execute("acp_agent", make_ctx(), "empty-meta")
            assert pid_is_alive(pid1)
            meta_path.write_text(orig_meta, encoding="utf-8")

            orig_session = session_path.read_text(encoding="utf-8")
            session_path.unlink()
            with pytest.raises(RuntimeError, match="missing"):
                manager3.execute("acp_agent", make_ctx(), "missing-session")
            assert pid_is_alive(pid1)
            session_path.write_text(orig_session, encoding="utf-8")
            manager3.stop_under(str(node_dir))
        finally:
            manager2.close_all()
    finally:
        manager1.close_all()

    assert wait_until(lambda: not pid_is_alive(pid1), timeout=8.0)


def test_h3_same_manager_residual_entry_and_high5_stream_disconnect_preserve_alive_tree(
    isolated_broker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, broker = isolated_broker
    fake_acp = tmp_path / "fake_acp_h3_h5.py"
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

    manager = HarnessProcesses()
    try:
        # High 5: Drop local Broker subscription socket on s0 -> next execute reattaches same PID (never kills it!).
        res0 = json.loads(manager.execute("acp_agent", ctx_for(*sessions[0]), "init-s0").text)
        pid0 = int(res0["pid"])
        adapter0 = manager.peek_adapter(str(sessions[0][1]))
        assert adapter0 is not None and adapter0.client._subscription is not None
        adapter0.client._subscription.close()
        assert wait_until(lambda: adapter0.client.broker_stream_lost, timeout=3.0)
        res0_again = json.loads(manager.execute("acp_agent", ctx_for(*sessions[0]), "after-drop").text)
        assert int(res0_again["pid"]) == pid0 and res0_again["prompt"] == "after-drop"

        # H3 (same manager): Detach s0 mid slow-old (residual stopped local entry remains in manager.processes!),
        # then create s1..s5 and s6 on the SAME manager -> s0 MUST NOT be evicted!
        errors: list[BaseException] = []
        worker = threading.Thread(
            target=lambda: _capture(lambda: manager.execute("acp_agent", ctx_for(*sessions[0]), "slow-old"), errors)
        )
        worker.start()
        assert wait_until(lambda: manager.status(str(sessions[0][1]))["state"] == "running", timeout=5.0)
        time.sleep(0.06)
        manager.detach_all()
        worker.join(timeout=5.0)
        assert pid_is_alive(pid0)

        pids = [pid0]
        for sid, sdir in sessions[1:6]:
            res = json.loads(manager.execute("acp_agent", ctx_for(sid, sdir), "hi").text)
            pids.append(int(res["pid"]))

        assert manager.status(str(sessions[0][1]))["state"] == "running"
        manager.execute("acp_agent", ctx_for(*sessions[6]), "seventh")
        assert pid_is_alive(pid0)
        assert wait_until(lambda: not pid_is_alive(pids[1]), timeout=8.0)
    finally:
        manager.stop_under(str(node_dir))
