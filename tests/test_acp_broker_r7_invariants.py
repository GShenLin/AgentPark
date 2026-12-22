"""Round-7 adversarial invariant tests: detach stream-drop prune guard, pending_claim triple, initial crash, draining admin retry, uncertain commit, paired snapshot."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
import time

import pytest

from src.harness.acp_session_state import AcpSessionState
from src.harness.contracts import HarnessContext
from src.harness.process_manager import HarnessProcesses
from src.process_broker import (
    BrokerCommitUncertainError,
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


def test_r7_blocker1_detach_stream_drop_never_prunes_committed_snapshot(
    isolated_broker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, broker = isolated_broker
    fake_acp = tmp_path / "fake_acp_b1_prune.py"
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
        committed_snap_before = broker.list_processes()[0]["state_snapshot_id"]
        assert committed_snap_before

        # Drop subscription right after AcpSessionState.save during detach commit -> MUST NOT prune committed_snap_before!
        orig_save = AcpSessionState.save
        drop_armed = {"flag": False}

        def drop_on_save(self, state_dir):
            orig_save(self, state_dir)
            if drop_armed["flag"]:
                drop_armed["flag"] = False
                adapter1 = manager1.peek_adapter(str(node_dir))
                if adapter1 is not None and adapter1.client._subscription is not None:
                    adapter1.client._subscription.close()
                    wait_until(lambda: adapter1.client.broker_stream_lost, timeout=3.0)

        monkeypatch.setattr(AcpSessionState, "save", drop_on_save)
        errors: list[BaseException] = []
        worker = threading.Thread(
            target=lambda: _capture(lambda: manager1.execute("acp_agent", make_ctx(), "tool-detach"), errors)
        )
        worker.start()
        assert wait_until(lambda: manager1.status(str(node_dir))["state"] == "running", timeout=5.0)
        time.sleep(0.08)
        drop_armed["flag"] = True
        manager1.detach_all()
        worker.join(timeout=5.0)
        monkeypatch.setattr(AcpSessionState, "save", orig_save)

        assert errors and isinstance(errors[0], BrokerStreamDisconnectedError)
        # Committed snapshot MUST still exist on disk and next manager MUST attach cleanly!
        state_dir = next((node_dir / ".harness" / "acp_agent" / "antigravity").glob("*/session.json")).parent
        assert (state_dir / f"{committed_snap_before}.json").is_file()

        manager2 = HarnessProcesses()
        try:
            res2 = json.loads(manager2.execute("acp_agent", make_ctx(), "recovered-ok").text)
            assert int(res2["pid"]) == pid1 and res2["prompt"] == "recovered-ok"
        finally:
            manager2.stop_under(str(node_dir))
    finally:
        manager1.close_all()

    assert wait_until(lambda: not pid_is_alive(pid1), timeout=8.0)


def test_r7_blocker2_fresh_manager_pending_claim_triple_cannot_steal_from_third_party(
    isolated_broker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, broker = isolated_broker
    fake_acp = tmp_path / "fake_acp_b2_triple.py"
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
    manager_c = HarnessProcesses()
    try:
        res_a = json.loads(manager_a.execute("acp_agent", make_ctx(), "warmup").text)
        pid1 = int(res_a["pid"])
        manager_a.detach_all()

        # Fresh manager B claims (expected=1, claim_id=X) -> succeeds on Broker (gen=2), then reply drops!
        orig_claim = ProcessBrokerClient.claim_writer
        drop_b_once = {"once": True}

        def drop_b_claim(self, *args, **kwargs):
            res = orig_claim(self, *args, **kwargs)
            if drop_b_once["once"]:
                drop_b_once["once"] = False
                raise BrokerUnavailableError("Simulated claim_writer reply drop for fresh B")
            return res

        monkeypatch.setattr(ProcessBrokerClient, "claim_writer", drop_b_claim)
        with pytest.raises(BrokerUnavailableError):
            manager_b.execute("acp_agent", make_ctx(), "b-first-claim")
        monkeypatch.setattr(ProcessBrokerClient, "claim_writer", orig_claim)

        # Third-party C claims (gen=3) and starts slow-old.
        c_results: list[str] = []
        c_errors: list[BaseException] = []

        def run_c() -> None:
            try:
                c_results.append(manager_c.execute("acp_agent", make_ctx(), "slow-old").text)
            except BaseException as exc:
                c_errors.append(exc)

        c_thread = threading.Thread(target=run_c)
        c_thread.start()
        assert wait_until(
            lambda: any(
                p.get("writer_generation", 0) >= 3 and bool(p.get("rpc_inflight"))
                for p in broker.list_processes()
            ),
            timeout=5.0,
        )

        # B retries with its immutable (pid, expected=1, X) -> MUST be rejected with BrokerStaleWriterError, never steal from C!
        with pytest.raises(BrokerStaleWriterError):
            manager_b.execute("acp_agent", make_ctx(), "b-retry-must-fail")
        with pytest.raises(BrokerStaleWriterError):
            manager_b.execute("acp_agent", make_ctx(), "b-retry-still-fenced")

        c_thread.join(timeout=8.0)
        assert not c_errors
        assert c_results and c_results[0].startswith(f"OLD:{pid1}:")
        assert int(broker.list_processes()[0]["writer_generation"]) == 3
    finally:
        manager_c.stop_under(str(node_dir))
        manager_b.close_all()
        manager_a.close_all()

    assert wait_until(lambda: not pid_is_alive(pid1), timeout=8.0)


def test_r7_high3_high5_pre_commit_initial_crash_and_uncertain_commit_preserve_recovery(
    isolated_broker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, broker = isolated_broker
    fake_acp = tmp_path / "fake_acp_h3_h5.py"
    _write_fake_acp(fake_acp)
    node_dir, config_path = _setup_acp_node(root, fake_acp, monkeypatch)

    def make_ctx() -> HarnessContext:
        return HarnessContext(
            str(config_path),
            str(node_dir),
            {"graph_id": "default", "node_instance_id": "ACP Agent", "session_id": "default"},
        )

    # High 3: Abort right at initial commit_rpc -> NO session.json left behind -> fresh manager recovers cleanly!
    orig_commit = ProcessBrokerClient.commit_rpc
    fail_init_commit = {"once": True}

    def abort_init_commit(self, *args, **kwargs):
        if fail_init_commit["once"]:
            fail_init_commit["once"] = False
            raise BrokerUnavailableError("Simulated crash at initial commit_rpc entry")
        return orig_commit(self, *args, **kwargs)

    monkeypatch.setattr(ProcessBrokerClient, "commit_rpc", abort_init_commit)
    m1 = HarnessProcesses()
    try:
        with pytest.raises(BrokerUnavailableError):
            m1.execute("acp_agent", make_ctx(), "init-crash")
        monkeypatch.setattr(ProcessBrokerClient, "commit_rpc", orig_commit)
        assert not list((node_dir / ".harness" / "acp_agent" / "antigravity").glob("*/session.json"))
    finally:
        m1.detach_all()

    # Fresh manager replaces abandoned startup and succeeds!
    m2 = HarnessProcesses()
    try:
        res1 = json.loads(m2.execute("acp_agent", make_ctx(), "fresh-after-init-crash").text)
        pid1 = int(res1["pid"])

        # High 5: Strip state_snapshot_id from commit_rpc reply -> raises BrokerCommitUncertainError AND preserves alive tree!
        strip_once = {"once": True}

        def stripped_commit(self, *args, **kwargs):
            res = dict(orig_commit(self, *args, **kwargs))
            if strip_once["once"]:
                strip_once["once"] = False
                res.pop("state_snapshot_id", None)
            return res

        monkeypatch.setattr(ProcessBrokerClient, "commit_rpc", stripped_commit)
        with pytest.raises(BrokerCommitUncertainError, match="verification mismatch"):
            m2.execute("acp_agent", make_ctx(), "uncertain-reply")
        monkeypatch.setattr(ProcessBrokerClient, "commit_rpc", orig_commit)
        assert pid_is_alive(pid1)
        assert len(broker.list_processes()) == 1

        res2 = json.loads(m2.execute("acp_agent", make_ctx(), "reconciled-ok").text)
        assert int(res2["pid"]) == pid1 and res2["prompt"] == "reconciled-ok"
    finally:
        m2.stop_under(str(node_dir))

    assert wait_until(lambda: not pid_is_alive(pid1), timeout=8.0)


def test_r7_high4_medium6_low_draining_admin_retry_paired_snapshot_and_close_failed_send(tmp_path: Path):
    ws = tmp_path / "ws_r7_broker"
    ws.mkdir()
    server = ProcessBrokerServer(str(ws))
    srv_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    srv_thread.start()
    client = ProcessBrokerClient(str(ws), endpoint=server.endpoint, auto_launch=False)
    try:
        summary = client.spawn(
            process_key="k:r7",
            argv=[sys.executable, "-u", "-c", "import sys, time\nfor raw in sys.stdin:\n    print(raw.strip(), flush=True)\n"],
            cwd=str(ws),
        )
        proc_id = summary["process_id"]
        child = server.get_child(process_id=proc_id)
        assert child is not None

        # Medium 6: Unpaired or mismatched (state_version, state_snapshot_id) rejected with zero side effects!
        with pytest.raises(BrokerError, match="together"):
            client.ack_seq(process_id=proc_id, applied_seq=0, state_version=1, writer_generation=1)
        with pytest.raises(BrokerError, match="does not match expected"):
            client.ack_seq(process_id=proc_id, applied_seq=0, state_version=1, state_snapshot_id="s_wrong_1_1", writer_generation=1)
        assert client.inspect(process_id=proc_id)["state_version"] == 0

        # High 4 + Low: Inject finish_close OSError -> shutdown fails keeping daemon alive in draining=True;
        # close_failed MUST block send_rpc & write; admin client MUST list, retry close, and retry shutdown!
        orig_finish = child.finish_close

        def fail_finish(*args, **kwargs):
            raise OSError("Simulated terminate failure")

        child.finish_close = fail_finish  # type: ignore[method-assign]
        with pytest.raises(BrokerError, match="Simulated terminate failure"):
            client.shutdown_broker(timeout=5.0)
        assert server.draining is True

        # Low defensive gap: close_failed rejects send_rpc and write too!
        with pytest.raises(RuntimeError, match="no longer running"):
            child.send_rpc(request_id=1, method="m", data="{}\n", writer_generation=1)
        with pytest.raises(RuntimeError, match="no longer running"):
            child.write("{}\n", writer_generation=1)

        # High 4: Standard auto_launch=False AND default auto_launch=True clients can list, close, and shutdown on draining=True!
        default_client = ProcessBrokerClient(str(ws), endpoint=server.endpoint, auto_launch=True)
        assert len(default_client.list_processes()) == 1
        admin = ProcessBrokerClient(str(ws), endpoint=server.endpoint, auto_launch=False)
        listed = admin.list_processes()
        assert len(listed) == 1 and listed[0]["close_failed"] is True
        child.finish_close = orig_finish  # type: ignore[method-assign]
        assert admin.close_process(process_id=proc_id, force_admin=True) is True
        assert admin.list_processes() == []
        # Cleanly shutdown the in-process server via raw shutdown RPC.
        reply = admin._raw_rpc(server.endpoint, {"op": "shutdown"}, timeout=5.0)
        assert reply.get("ok") is True
    finally:
        server.shutdown()
        srv_thread.join(timeout=3.0)
        server.drain_and_close_all_children()
        server.server_close()


def test_r8_transient_probe_fence_interleaved_claims_malformed_commit_and_claim_id_strictness(
    isolated_broker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, broker = isolated_broker
    fake_acp = tmp_path / "fake_acp_r8.py"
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
    manager_c = HarnessProcesses()
    try:
        res_a = json.loads(manager_a.execute("acp_agent", make_ctx(), "warmup").text)
        pid1 = int(res_a["pid"])
        proc_id = broker.list_processes()[0]["process_id"]

        # Medium 5: Reused claim_id with missing or altered expected_generation MUST be rejected!
        c1 = broker.claim_writer(process_id=proc_id, expected_generation=1, claim_id="cid-strict")
        assert int(c1["writer_generation"]) == 2
        c1_idem = broker.claim_writer(process_id=proc_id, expected_generation=1, claim_id="cid-strict")
        assert int(c1_idem["writer_generation"]) == 2
        with pytest.raises(BrokerStaleWriterError):
            broker.claim_writer(process_id=proc_id, expected_generation=None, claim_id="cid-strict")
        with pytest.raises(BrokerStaleWriterError):
            broker.claim_writer(process_id=proc_id, expected_generation=2, claim_id="cid-strict")

        # Blocker 1: Establish superseded fence on A, then inject TimeoutError on ping -> fence MUST stay!
        res_c = json.loads(manager_c.execute("acp_agent", make_ctx(), "c-takeover").text)
        assert int(res_c["pid"]) == pid1
        with pytest.raises(BrokerStaleWriterError):
            manager_a.execute("acp_agent", make_ctx(), "a-gets-fenced")

        orig_raw_rpc = ProcessBrokerClient._raw_rpc

        def timeout_ping(self, endpoint, payload, *, timeout=10.0):
            if payload.get("op") == "ping":
                raise TimeoutError("transient ping timeout")
            return orig_raw_rpc(self, endpoint, payload, timeout=timeout)

        monkeypatch.setattr(ProcessBrokerClient, "_raw_rpc", timeout_ping)
        with pytest.raises(BrokerUnavailableError):
            manager_a.execute("acp_agent", make_ctx(), "a-during-timeout")
        monkeypatch.setattr(ProcessBrokerClient, "_raw_rpc", orig_raw_rpc)
        # Fence MUST STILL hold after timeout clears!
        with pytest.raises(BrokerStaleWriterError):
            manager_a.execute("acp_agent", make_ctx(), "a-still-fenced-after-timeout")

        # High 3 + R10/R11 High 2b: Malformed commit_rpc/send_rpc/ping replies -> BrokerCommitUncertainError + preserve tree!
        for bad_kind, target_op in (
            ("bad_ver", "commit_rpc"),
            ("missing_process", "commit_rpc"),
            ("empty_dict", "commit_rpc"),
            ("bare_false", "commit_rpc"),
            ("false_with_process", "commit_rpc"),
            ("missing_process", "send_rpc"),
        ):
            armed = {"once": True}

            def bad_rpc_reply(self, endpoint, payload, *, timeout=10.0):
                reply = orig_raw_rpc(self, endpoint, payload, timeout=timeout)
                if armed["once"] and payload.get("op") == target_op:
                    armed["once"] = False
                    if bad_kind == "empty_dict":
                        return {}
                    if bad_kind == "bare_false":
                        return {"ok": False}
                    if bad_kind == "false_with_process":
                        return {"ok": False, "process": reply.get("process")}
                    reply = dict(reply)
                    if bad_kind == "bad_ver":
                        proc_copy = dict(reply["process"])
                        proc_copy["state_version"] = "invalid"
                        reply["process"] = proc_copy
                    else:
                        reply.pop("process", None)
                return reply

            monkeypatch.setattr(ProcessBrokerClient, "_raw_rpc", bad_rpc_reply)
            with pytest.raises(BrokerCommitUncertainError):
                manager_c.execute("acp_agent", make_ctx(), f"bad-reply-{target_op}-{bad_kind}")
            monkeypatch.setattr(ProcessBrokerClient, "_raw_rpc", orig_raw_rpc)
            assert pid_is_alive(pid1)
            assert len(broker.list_processes()) == 1

        # R11/R12 High 2a: Malformed ping replies (non-int protocol_version, missing draining, error_code present) rejected!
        bad_ping_client = ProcessBrokerClient(str(root), auto_launch=False)
        for bad_ping in (
            {"ok": True, "protocol_version": "wrong", "draining": False},
            {"ok": True, "protocol_version": 3},
            {"ok": True, "protocol_version": 3, "draining": False, "error_code": {}},
        ):
            monkeypatch.setattr(
                ProcessBrokerClient,
                "_raw_rpc",
                lambda self, ep, payload, *, timeout=10.0, _bp=bad_ping: (
                    dict(_bp) if payload.get("op") == "ping" else orig_raw_rpc(self, ep, payload, timeout=timeout)
                ),
            )
            assert bad_ping_client.peek_endpoint() is None
        monkeypatch.setattr(ProcessBrokerClient, "_raw_rpc", orig_raw_rpc)
        assert pid_is_alive(pid1)

        # R12 High 2: Malformed error_code in ok=False commit_rpc reply ({}, [], 0, False, None) -> BrokerCommitUncertainError + preserve tree!
        for bad_code in ({}, [], 0, False, None, ""):
            armed_code = {"once": True}

            def bad_err_code_commit(self, endpoint, payload, *, timeout=10.0, _bc=bad_code):
                reply = orig_raw_rpc(self, endpoint, payload, timeout=timeout)
                if armed_code["once"] and payload.get("op") == "commit_rpc":
                    armed_code["once"] = False
                    return {"ok": False, "error": "bad code", "error_code": _bc}
                return reply

            monkeypatch.setattr(ProcessBrokerClient, "_raw_rpc", bad_err_code_commit)
            with pytest.raises(BrokerCommitUncertainError):
                manager_c.execute("acp_agent", make_ctx(), f"bad-err-code-{type(bad_code).__name__}")
            monkeypatch.setattr(ProcessBrokerClient, "_raw_rpc", orig_raw_rpc)
            assert pid_is_alive(pid1)
            assert len(broker.list_processes()) == 1

        res_c2 = json.loads(manager_c.execute("acp_agent", make_ctx(), "c-recovered-after-malformed").text)
        assert int(res_c2["pid"]) == pid1 and res_c2["prompt"] == "c-recovered-after-malformed"

        # Blocker 2: First claim conflict on fresh B -> B MUST set persistent fence so 2nd retry cannot steal!
        manager_c.detach_all()
        orig_claim = ProcessBrokerClient.claim_writer
        b_paused = threading.Event()
        b_release = threading.Event()
        arm_b = {"once": True}

        def pause_b_claim(self, *args, **kwargs):
            if arm_b["once"]:
                arm_b["once"] = False
                b_paused.set()
                b_release.wait(timeout=10.0)
            return orig_claim(self, *args, **kwargs)

        monkeypatch.setattr(ProcessBrokerClient, "claim_writer", pause_b_claim)
        b_errs: list[BaseException] = []
        b_thread = threading.Thread(
            target=lambda: _capture(lambda: manager_b.execute("acp_agent", make_ctx(), "b-race"), b_errs)
        )
        b_thread.start()
        assert b_paused.wait(timeout=5.0)

        # C wins first while B is paused before claim_writer!
        res_c3 = json.loads(manager_c.execute("acp_agent", make_ctx(), "c-wins-race").text)
        assert int(res_c3["pid"]) == pid1
        b_release.set()
        b_thread.join(timeout=5.0)
        monkeypatch.setattr(ProcessBrokerClient, "claim_writer", orig_claim)

        assert b_errs and isinstance(b_errs[0], BrokerStaleWriterError)
        # B's 2nd retry MUST be blocked by persistent fence!
        with pytest.raises(BrokerStaleWriterError):
            manager_b.execute("acp_agent", make_ctx(), "b-second-retry-fenced")
        assert pid_is_alive(pid1)

        # Round-9 Medium: Lifetime claim_id uniqueness -> historical claim_id X cannot re-enter after Y!
        cur_gen = int(broker.list_processes()[0]["writer_generation"])
        assert int(broker.claim_writer(process_id=proc_id, expected_generation=cur_gen, claim_id="cid-hist-X")["writer_generation"]) == cur_gen + 1
        assert int(broker.claim_writer(process_id=proc_id, expected_generation=cur_gen + 1, claim_id="cid-hist-Y")["writer_generation"]) == cur_gen + 2
        with pytest.raises(BrokerStaleWriterError):
            broker.claim_writer(process_id=proc_id, expected_generation=cur_gen + 2, claim_id="cid-hist-X")
        assert int(broker.list_processes()[0]["writer_generation"]) == cur_gen + 2

        # Round-9 Blocker 1: Momentarily rename process-broker.json (even clearing cached endpoint) ->
        # OS lock proves broker is alive -> fence MUST stay (NEVER cleared!).
        from src.process_broker import broker_state_path
        from src.process_broker.workspace import _CLIENT_LOCK, _WORKSPACE_CLIENTS

        state_file = Path(broker_state_path(str(root)))
        backup_file = state_file.with_suffix(".json.bak")
        with _CLIENT_LOCK:
            saved_clients = dict(_WORKSPACE_CLIENTS)
            _WORKSPACE_CLIENTS.clear()
        state_file.rename(backup_file)
        try:
            with pytest.raises(BrokerUnavailableError):
                manager_a.execute("acp_agent", make_ctx(), "a-while-state-file-renamed")
        finally:
            backup_file.rename(state_file)
            with _CLIENT_LOCK:
                _WORKSPACE_CLIENTS.update(saved_clients)
        with pytest.raises(BrokerStaleWriterError):
            manager_a.execute("acp_agent", make_ctx(), "a-still-fenced-after-state-file-restored")

        # Round-9/12 High 2: Malformed inspect replies (missing 'process', string ok, falsy error/error_code) MUST NOT clear fence!
        for bad_inspect_reply in (
            {"ok": True},
            {"ok": "false", "process": None},
            {"ok": True, "process": None, "error_code": {}},
            {"ok": True, "process": None, "error_code": []},
            {"ok": True, "process": None, "error_code": 0},
            {"ok": True, "process": None, "error_code": False},
            {"ok": True, "process": None, "error_code": None},
            {"ok": True, "process": None, "error": ""},
        ):
            strip_inspect = {"once": True}

            def malformed_inspect(self, endpoint, payload, *, timeout=10.0):
                reply = orig_raw_rpc(self, endpoint, payload, timeout=timeout)
                if strip_inspect["once"] and payload.get("op") == "inspect":
                    strip_inspect["once"] = False
                    return dict(bad_inspect_reply)
                return reply

            monkeypatch.setattr(ProcessBrokerClient, "_raw_rpc", malformed_inspect)
            with pytest.raises(BrokerUnavailableError):
                manager_a.execute("acp_agent", make_ctx(), "a-during-malformed-inspect")
            monkeypatch.setattr(ProcessBrokerClient, "_raw_rpc", orig_raw_rpc)
            with pytest.raises(BrokerStaleWriterError):
                manager_a.execute("acp_agent", make_ctx(), "a-still-fenced-after-malformed-inspect")

        # Round-10/11 Blocker 1: Cleared cache + os.path.isdir returning False + missing state file + invalid UTF-8 MUST keep fence!
        import os as _os
        orig_isdir = _os.path.isdir

        with _CLIENT_LOCK:
            saved_clients2 = dict(_WORKSPACE_CLIENTS)
            _WORKSPACE_CLIENTS.clear()
        state_file.rename(backup_file)
        monkeypatch.setattr(_os.path, "isdir", lambda _p: False)
        try:
            with pytest.raises(BrokerUnavailableError):
                manager_a.execute("acp_agent", make_ctx(), "a-during-hidden-dir-and-missing-state")
        finally:
            monkeypatch.setattr(_os.path, "isdir", orig_isdir)
            backup_file.rename(state_file)
            with _CLIENT_LOCK:
                _WORKSPACE_CLIENTS.update(saved_clients2)
        with pytest.raises(BrokerStaleWriterError):
            manager_a.execute("acp_agent", make_ctx(), "a-still-fenced-after-hidden-dir")

        # Low: Invalid UTF-8 bytes in process-broker.json returns unknown (never crashes with UnicodeDecodeError).
        orig_bytes = state_file.read_bytes()
        with _CLIENT_LOCK:
            saved_clients3 = dict(_WORKSPACE_CLIENTS)
            _WORKSPACE_CLIENTS.clear()
        state_file.write_bytes(b"\xff\xfe")
        try:
            with pytest.raises(BrokerUnavailableError):
                manager_a.execute("acp_agent", make_ctx(), "a-during-invalid-utf8-state")
        finally:
            state_file.write_bytes(orig_bytes)
            with _CLIENT_LOCK:
                _WORKSPACE_CLIENTS.update(saved_clients3)
        with pytest.raises(BrokerStaleWriterError):
            manager_a.execute("acp_agent", make_ctx(), "a-still-fenced-after-invalid-utf8")

        # Round-9 High 3: Real TCP half-frame truncation in read_frame raises BrokerUnavailableError (not JSONDecodeError)!
        import socket
        from src.process_broker.protocol import read_frame

        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(1)
        port = srv_sock.getsockname()[1]

        def send_half_frame() -> None:
            conn, _ = srv_sock.accept()
            try:
                conn.sendall(b'{"ok":true,"process":{"process_id":"abc","state_ver')
                conn.shutdown(socket.SHUT_WR)
            finally:
                conn.close()

        t_half = threading.Thread(target=send_half_frame)
        t_half.start()
        cli_sock = socket.create_connection(("127.0.0.1", port), timeout=3.0)
        try:
            with cli_sock.makefile("rb") as rf:
                with pytest.raises(BrokerUnavailableError, match="truncated"):
                    read_frame(rf)
        finally:
            cli_sock.close()
            t_half.join(timeout=3.0)
            srv_sock.close()
    finally:
        manager_c.stop_under(str(node_dir))
        manager_b.close_all()
        manager_a.close_all()

    assert wait_until(lambda: not pid_is_alive(pid1), timeout=8.0)
