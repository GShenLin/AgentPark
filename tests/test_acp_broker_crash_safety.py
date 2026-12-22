"""Round-5 adversarial crash-safety tests: stream-drop B2, versioned journal H1/H2, H3, High4/5, close_failed."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from src.harness.acp_permission import NodePermission
from src.harness.acp_session_state import AcpSessionState
from src.harness.contracts import AcpStatePersistError, HarnessContext, HarnessTurnError
from src.harness.events import HarnessEvents
from src.harness.process_manager import HarnessProcesses
from src.process_broker import (
    BROKER_PROTOCOL_VERSION,
    BrokerError,
    BrokerStaleWriterError,
    BrokerStreamDisconnectedError,
    BrokerUnavailableError,
    ProcessBrokerClient,
    shutdown_workspace_process_broker,
)
from src.process_broker.daemon import ProcessBrokerServer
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


def test_b2_stream_dropped_old_owner_cannot_reclaim_busy_new_owner(
    isolated_broker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, broker = isolated_broker
    fake_acp = tmp_path / "fake_acp_b2_drop.py"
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

        # A loses its local subscription before B claims (so A never receives a superseded event).
        adapter_a = manager_a.peek_adapter(str(node_dir))
        assert adapter_a is not None and adapter_a.client._subscription is not None
        adapter_a.client._subscription.close()
        assert wait_until(lambda: adapter_a.client.broker_stream_lost, timeout=3.0)

        # B takes over (gen=2) and starts slow-old.
        b_results: list[str] = []
        b_errors: list[BaseException] = []

        def run_b() -> None:
            try:
                b_results.append(manager_b.execute("acp_agent", make_ctx(), "slow-old").text)
            except BaseException as exc:
                b_errors.append(exc)

        b_thread = threading.Thread(target=run_b)
        b_thread.start()
        assert wait_until(
            lambda: any(
                p.get("writer_generation", 0) >= 2 and bool(p.get("rpc_inflight"))
                for p in broker.list_processes()
            ),
            timeout=5.0,
        )

        # A retries while B is busy -> MUST CAS on A's old gen=1, fail with BrokerStaleWriterError, never disturb B!
        with pytest.raises(BrokerStaleWriterError):
            manager_a.execute("acp_agent", make_ctx(), "stale-reclaim")
        # Subsequent retry on A remains fenced.
        with pytest.raises(BrokerStaleWriterError):
            manager_a.execute("acp_agent", make_ctx(), "stale-reclaim-2")

        b_thread.join(timeout=8.0)
        assert not b_errors
        assert b_results and b_results[0].startswith(f"OLD:{pid1}:")
        assert pid_is_alive(pid1)
        assert len(broker.list_processes()) == 1
        assert int(broker.list_processes()[0]["writer_generation"]) == 2
    finally:
        manager_b.stop_under(str(node_dir))
        manager_a.close_all()

    assert wait_until(lambda: not pid_is_alive(pid1), timeout=8.0)


def test_h1_h2_crash_between_finish_daemon_save_and_broker_commit_recovers_via_journal(
    isolated_broker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, broker = isolated_broker
    fake_acp = tmp_path / "fake_acp_journal.py"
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
        with pytest.raises(HarnessTurnError, match="NOT_FOUND"):
            manager1.execute("acp_agent", make_ctx(), "daemon-404")

        # Simulate hard crash right BEFORE Broker commit_rpc during finish-daemon
        # (after session_meta.json was already overwritten with pending_tools={}).
        orig_commit = ProcessBrokerClient.commit_rpc

        def crash_before_commit(self, *args, **kwargs):
            raise BrokerUnavailableError("Simulated abrupt crash before Broker commit_rpc")

        monkeypatch.setattr(ProcessBrokerClient, "commit_rpc", crash_before_commit)
        with pytest.raises(BrokerUnavailableError, match="Simulated abrupt crash"):
            manager1.execute("acp_agent", make_ctx(), "finish-daemon")
        monkeypatch.setattr(ProcessBrokerClient, "commit_rpc", orig_commit)

        meta_path = next((node_dir / ".harness" / "acp_agent" / "antigravity").glob("*/session_meta.json"))
        assert json.loads(meta_path.read_text(encoding="utf-8")).get("pending_tools") == {}
        snap = broker.list_processes()[0]
        assert snap["rpc_inflight"]  # finish-daemon still uncommitted in Broker!

        # Fresh manager MUST load committed journal snapshot (with bg-1 intact), settle finish-daemon, and succeed!
        manager2 = HarnessProcesses()
        try:
            res2 = json.loads(manager2.execute("acp_agent", make_ctx(), "after-journal-recovery").text)
            assert int(res2["pid"]) == pid1
            assert res2["prompt"] == "after-journal-recovery"
            assert json.loads(meta_path.read_text(encoding="utf-8")).get("pending_tools") == {}
        finally:
            manager2.stop_under(str(node_dir))
    finally:
        manager1.close_all()

    assert wait_until(lambda: not pid_is_alive(pid1), timeout=8.0)


def test_h3_superseded_ready_entry_eviction_cannot_kill_new_owner(
    isolated_broker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, broker = isolated_broker
    fake_acp = tmp_path / "fake_acp_h3_stale.py"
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

    manager_a = HarnessProcesses()
    manager_b = HarnessProcesses()
    try:
        res0 = json.loads(manager_a.execute("acp_agent", ctx_for(*sessions[0]), "a-s0").text)
        pid0 = int(res0["pid"])
        # B claims s0 and runs a turn; A's local entry still sits in "ready" with broker_superseded=True.
        res_b = json.loads(manager_b.execute("acp_agent", ctx_for(*sessions[0]), "b-s0").text)
        assert int(res_b["pid"]) == pid0
        a_entry = manager_a.processes[sessions[0][1].resolve()]
        assert wait_until(lambda: a_entry.adapter.client.broker_superseded, timeout=3.0)
        assert a_entry.state == "ready"

        # A opens s1..s6 -> auto-eviction on A MUST NOT kill B's s0!
        for sid, sdir in sessions[1:7]:
            manager_a.execute("acp_agent", ctx_for(sid, sdir), "a-other")

        assert pid_is_alive(pid0)
        assert manager_b.peek_adapter(str(sessions[0][1])) is not None
        res_b2 = json.loads(manager_b.execute("acp_agent", ctx_for(*sessions[0]), "b-still-ok").text)
        assert int(res_b2["pid"]) == pid0 and res_b2["prompt"] == "b-still-ok"
    finally:
        manager_b.stop_under(str(node_dir))
        manager_a.close_all()


def test_high4_high5_interaction_stream_drop_and_save_or_rpc_loss_preserve_broker_tree(
    isolated_broker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from src.harness import acp_permission as perm_mod

    # High 4: Stream disconnect during permission wait raises BrokerStreamDisconnectedError (not RuntimeError).
    closed_ids: list[str] = []

    def _fake_item(status: str = "pending") -> dict:
        return {
            "id": "int-drop",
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
    dropped = {"flag": False}

    def _check_transport() -> None:
        if dropped["flag"]:
            raise BrokerStreamDisconnectedError("stream lost")

    timer = threading.Timer(0.1, lambda: dropped.__setitem__("flag", True))
    timer.start()
    req = SimpleNamespace(
        cancel_source=None, acp_config=("antigravity", {}), cwd=".", graph_id="default", node_instance_id="ACP Agent"
    )
    perm = NodePermission(
        req, HarnessEvents("acp_agent", "acp:native", None), alive=lambda: not dropped["flag"], check_transport=_check_transport
    )
    try:
        with pytest.raises(BrokerStreamDisconnectedError):
            perm({"toolCallId": "c1", "title": "run"}, interrupted=lambda: False)
        assert closed_ids == ["int-drop"]
    finally:
        timer.cancel()

    # High 5: Mid-turn save OSError AND Broker commit_rpc reply drop both preserve live Broker tree!
    root, broker = isolated_broker
    fake_acp = tmp_path / "fake_acp_h5.py"
    _write_fake_acp(fake_acp)
    node_dir, config_path = _setup_acp_node(root, fake_acp, monkeypatch)

    def make_ctx() -> HarnessContext:
        return HarnessContext(
            str(config_path),
            str(node_dir),
            {"graph_id": "default", "node_instance_id": "ACP Agent", "session_id": "default"},
        )

    manager = HarnessProcesses()
    try:
        res1 = json.loads(manager.execute("acp_agent", make_ctx(), "warmup").text)
        pid1 = int(res1["pid"])

        # ① Mid-turn save OSError during daemon-404 preserves live Broker child!
        orig_save = AcpSessionState.save
        fail_save = {"once": True}

        def failing_save(self, state_dir):
            if fail_save["once"]:
                fail_save["once"] = False
                raise OSError("mid-turn disk error")
            return orig_save(self, state_dir)

        monkeypatch.setattr(AcpSessionState, "save", failing_save)
        with pytest.raises(AcpStatePersistError, match="mid-turn disk error"):
            manager.execute("acp_agent", make_ctx(), "daemon-404")
        monkeypatch.setattr(AcpSessionState, "save", orig_save)
        assert pid_is_alive(pid1)
        assert len(broker.list_processes()) == 1

        # Next turn reattaches to same PID and recovers cleanly!
        res_bg = json.loads(manager.execute("acp_agent", make_ctx(), "finish-daemon").text)
        assert int(res_bg["pid"]) == pid1 and res_bg["bg_finished"] is True

        # ② Broker commit_rpc reply drop (BrokerUnavailableError) preserves live Broker child!
        orig_commit = ProcessBrokerClient.commit_rpc
        drop_reply = {"once": True}

        def dropping_commit(self, *args, **kwargs):
            res = orig_commit(self, *args, **kwargs)
            if drop_reply["once"]:
                drop_reply["once"] = False
                raise BrokerUnavailableError("Simulated reply drop after commit_rpc")
            return res

        monkeypatch.setattr(ProcessBrokerClient, "commit_rpc", dropping_commit)
        with pytest.raises(BrokerUnavailableError):
            manager.execute("acp_agent", make_ctx(), "reply-drop-turn")
        monkeypatch.setattr(ProcessBrokerClient, "commit_rpc", orig_commit)
        assert pid_is_alive(pid1)
        assert len(broker.list_processes()) == 1

        res_ok = json.loads(manager.execute("acp_agent", make_ctx(), "post-drop-ok").text)
        assert int(res_ok["pid"]) == pid1 and res_ok["prompt"] == "post-drop-ok"
    finally:
        manager.stop_under(str(node_dir))

    assert wait_until(lambda: not pid_is_alive(pid1), timeout=8.0)


def test_medium6_broker_close_failed_state_blocks_attach_and_allows_admin_retry(tmp_path: Path):
    ws = tmp_path / "ws_close_fail"
    ws.mkdir()
    server = ProcessBrokerServer(str(ws))
    try:
        summary = server.spawn(
            process_key="k:fail",
            argv=[sys.executable, "-u", "-c", "import time; time.sleep(60)"],
            cwd=str(ws),
            env=None,
            signature="sig",
            metadata={},
        )
        proc_id = summary["process_id"]
        child = server.get_child(process_id=proc_id)
        assert child is not None
        orig_finish = child.finish_close

        def broken_finish(*args, **kwargs):
            raise OSError("Simulated close failure")

        child.finish_close = broken_finish  # type: ignore[method-assign]
        with pytest.raises(OSError, match="Simulated close failure"):
            server.close_child(process_id=proc_id, force_admin=True)

        # Child remains tracked in close_failed state: NOT alive, NOT attachable, ALL mutators rejected, key reserved.
        inspected = child.summary()
        assert inspected["alive"] is False
        assert inspected["close_failed"] is True
        with pytest.raises(RuntimeError, match="no longer running"):
            child.claim_writer()
        with pytest.raises(RuntimeError, match="no longer running"):
            child.ack_seq(applied_seq=0, state_version=99, writer_generation=1)
        with pytest.raises(RuntimeError, match="no longer running"):
            child.update_metadata({"x": 1}, writer_generation=1)
        with pytest.raises(FileExistsError):
            server.spawn(
                process_key="k:fail",
                argv=[sys.executable, "-u", "-c", "import time; time.sleep(60)"],
                cwd=str(ws),
                env=None,
                signature="sig",
                metadata={},
            )

        # Admin retry after fault clears disposes cleanly.
        child.finish_close = orig_finish  # type: ignore[method-assign]
        assert server.close_child(process_id=proc_id, force_admin=True) is True
        assert server.get_child(process_id=proc_id) is None
    finally:
        server.drain_and_close_all_children()
        server.server_close()


def test_r6_immutable_snapshot_prune_race_config_fence_initial_save_and_idempotent_claim(
    isolated_broker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import src.harness.acp_broker_attach as attach_mod

    assert BROKER_PROTOCOL_VERSION == 3
    root, broker = isolated_broker
    fake_acp = tmp_path / "fake_acp_r6.py"
    _write_fake_acp(fake_acp)
    node_dir, config_path = _setup_acp_node(root, fake_acp, monkeypatch)

    def make_ctx(dispatch_id: str = "") -> HarnessContext:
        vals = {"graph_id": "default", "node_instance_id": "ACP Agent", "session_id": "default"}
        if dispatch_id:
            vals["active_group_dispatch_id"] = dispatch_id
        return HarnessContext(str(config_path), str(node_dir), vals)

    # High 3: Initial save OSError during first open() MUST NOT publish acp_ready=True; fresh manager recovers!
    orig_save = AcpSessionState.save
    fail_first = {"once": True}

    def fail_initial_save(self, state_dir):
        if fail_first["once"]:
            fail_first["once"] = False
            raise OSError("initial disk full")
        return orig_save(self, state_dir)

    monkeypatch.setattr(AcpSessionState, "save", fail_initial_save)
    m_init = HarnessProcesses()
    try:
        with pytest.raises(AcpStatePersistError, match="initial disk full"):
            m_init.execute("acp_agent", make_ctx(), "first-try")
        monkeypatch.setattr(AcpSessionState, "save", orig_save)
        procs = broker.list_processes()
        assert len(procs) == 1 and procs[0]["metadata"]["acp_ready"] is False and procs[0]["state_version"] == 0
    finally:
        m_init.detach_all()

    # Fresh manager A cleanly replaces abandoned unready startup process and warms up.
    manager_a = HarnessProcesses()
    manager_b = HarnessProcesses()
    manager_c = HarnessProcesses()
    try:
        res_a = json.loads(manager_a.execute("acp_agent", make_ctx(), "warmup").text)
        pid1 = int(res_a["pid"])

        # Medium 5: Stream drop + claim_writer reply loss -> A retries with same claim_id and recovers same PID!
        adapter_a = manager_a.peek_adapter(str(node_dir))
        assert adapter_a is not None and adapter_a.client._subscription is not None
        adapter_a.client._subscription.close()
        assert wait_until(lambda: adapter_a.client.broker_stream_lost, timeout=3.0)

        orig_claim = ProcessBrokerClient.claim_writer
        drop_claim_once = {"once": True}

        def dropping_claim(self, *args, **kwargs):
            res = orig_claim(self, *args, **kwargs)
            if drop_claim_once["once"]:
                drop_claim_once["once"] = False
                raise BrokerUnavailableError("Simulated claim_writer reply loss")
            return res

        monkeypatch.setattr(ProcessBrokerClient, "claim_writer", dropping_claim)
        with pytest.raises(BrokerUnavailableError):
            manager_a.execute("acp_agent", make_ctx(), "claim-drop")
        monkeypatch.setattr(ProcessBrokerClient, "claim_writer", orig_claim)

        res_a2 = json.loads(manager_a.execute("acp_agent", make_ctx(), "after-claim-retry").text)
        assert int(res_a2["pid"]) == pid1 and res_a2["prompt"] == "after-claim-retry"

        # Blocker 1: Pause A in prune_obsolete_state_snapshots while B claims and commits v+1 -> A cannot delete B's snapshot!
        orig_prune = attach_mod.prune_obsolete_state_snapshots
        a_paused = threading.Event()
        release_a = threading.Event()
        pause_armed = {"flag": True}

        def pausing_prune(state_dir, *, process_id, committed_generation, committed_version):
            if pause_armed["flag"]:
                pause_armed["flag"] = False
                a_paused.set()
                release_a.wait(timeout=10.0)
            return orig_prune(
                state_dir,
                process_id=process_id,
                committed_generation=committed_generation,
                committed_version=committed_version,
            )

        monkeypatch.setattr(attach_mod, "prune_obsolete_state_snapshots", pausing_prune)
        a_err: list[BaseException] = []
        a_thread = threading.Thread(
            target=lambda: _capture(lambda: manager_a.execute("acp_agent", make_ctx(), "a-commit-pause"), a_err)
        )
        a_thread.start()
        assert a_paused.wait(timeout=5.0)

        res_b = json.loads(manager_b.execute("acp_agent", make_ctx(), "b-advance-version").text)
        assert int(res_b["pid"]) == pid1
        release_a.set()
        a_thread.join(timeout=5.0)
        assert not a_err
        monkeypatch.setattr(attach_mod, "prune_obsolete_state_snapshots", orig_prune)

        # B detaches; C MUST attach cleanly using B's intact immutable snapshot!
        manager_b.detach_all()
        res_c = json.loads(manager_c.execute("acp_agent", make_ctx(), "c-after-race").text)
        assert int(res_c["pid"]) == pid1 and res_c["prompt"] == "c-after-race"

        # Blocker 2: C drops stream too; old stream-dropped A with changed dispatch_id MUST raise BrokerStaleWriterError (never kill C)!
        adapter_c = manager_c.peek_adapter(str(node_dir))
        assert adapter_c is not None and adapter_c.client._subscription is not None
        adapter_c.client._subscription.close()
        assert wait_until(lambda: adapter_c.client.broker_stream_lost, timeout=3.0)
        with pytest.raises(BrokerStaleWriterError):
            manager_a.execute("acp_agent", make_ctx(dispatch_id="changed-sig"), "a-incompatible-stale")
        assert pid_is_alive(pid1)
        with pytest.raises(BrokerStaleWriterError):
            manager_a.execute("acp_agent", make_ctx(), "a-still-fenced")
        assert pid_is_alive(pid1)
    finally:
        manager_c.stop_under(str(node_dir))
        manager_b.close_all()
        manager_a.close_all()

    assert wait_until(lambda: not pid_is_alive(pid1), timeout=8.0)
