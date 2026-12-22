"""Integration tests for B2 restart recovery (executor preservation, dual sessions, evidence) and A1.2 cache scoping."""
from __future__ import annotations

import json
import queue
import threading
import time
from types import SimpleNamespace

import pytest

from nodes.codex_node.runtime.active_turn import (
    CodexRestartVerificationError,
    reattach_active_turn,
    reconcile_restart_recovery,
)
from nodes.codex_node.runtime.app_server_client import CodexAppServerError
from nodes.codex_node.runtime.session_manager import CodexSessionManager, CodexSessionSpec
from nodes.codex_node.runtime.thread_state import (
    THREAD_STATE_FILENAME,
    read_active_turn_state,
    write_active_turn_state,
)
from src.node_storage.node_memory_errors import NodeMemoryPersistenceError, NodeMemoryPersistenceFailure
from src.runtime_cancellation import CancellationRequested
from src.web_backend.node_execution.post_execution import finalize_node_turn
from src.web_backend.node_execution.turn_executor import execute_node_turn
from src.web_backend.restart_pending_messages import build_restart_pending_messages
from src.web_backend.restart_recovery import RestartRecoveryCoordinator


def _seed_claimed_restart(tmp_path, *, session_ids: list[str], restart_id: str = "rst-1", owner_id: str = "owner-1"):
    cache_dir = tmp_path / "cache"
    graphs_dir = tmp_path / "graphs"
    node_dir = graphs_dir / "g1" / "codex_1"
    node_dir.mkdir(parents=True, exist_ok=True)
    config_path = node_dir / "config.json"
    config_path.write_text(json.dumps({"node_id": "codex_1", "type_id": "codex_node"}), encoding="utf-8")

    inflight_map = {sid: {"trace_id": f"trace-{sid}", "payload": f"msg-{sid}", "session_id": sid} for sid in session_ids}
    checkpoint = {
        "schema_version": 1, "kind": "agentpark_restart_checkpoint", "restart_id": restart_id,
        "graph_id": "g1", "node_id": "codex_1", "node_type_id": "codex_node",
        "created_at": "2026-01-01T00:00:00+00:00",
        "config_relative_path": "g1/codex_1/config.json",
        "runtime_state": {
            "state": "working",
            "inflight": inflight_map[session_ids[0]],
            "inflight_sessions": inflight_map if len(session_ids) > 1 else {},
        },
    }
    state_file = cache_dir / "restart" / "state" / f"{restart_id}_g1_codex_1.json"
    tag_file = cache_dir / "restart" / "g1_codex_1.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(checkpoint), encoding="utf-8")
    tag = {
        "schema_version": 1, "kind": "agentpark_restart_tag", "restart_id": restart_id,
        "graph_id": "g1", "node_id": "codex_1", "node_type_id": "codex_node",
        "status": "claimed", "claimed_by_runtime_owner_id": owner_id,
        "state_path": f"state/{restart_id}_g1_codex_1.json",
        "config_relative_path": "g1/codex_1/config.json",
    }
    if len(session_ids) > 1:
        tag["remaining_session_ids"] = list(session_ids)
    tag_file.write_text(json.dumps(tag), encoding="utf-8")
    return cache_dir, graphs_dir, config_path, state_file, tag_file


def _make_turn_state(config_path, *, restart_id: str = "rst-1", session_id: str = "default"):
    return SimpleNamespace(
        safe_graph_id="g1", entry="codex_1", type_id="codex_node", depth=0, link_id="",
        uses_node_goal=False, visited=[], config_path=str(config_path),
        messages_path=str(config_path.parent / "messages.json"),
        cfg={"type_id": "codex_node", "provider_id": "p1"}, trace_id="trace-1", session_id=session_id, source="chat",
        pending_message={"id": "m1", "role": "user", "parts": [{"type": "text", "text": "hi"}]},
        pending_item={"payload": {"id": "m1", "role": "user", "parts": [{"type": "text", "text": "hi"}]}},
        pending_full="hi", context={"access_role": "developer"}, delivery_chain=(),
        started=time.monotonic(), started_epoch_ms=1000, cancel_event=threading.Event(),
        stop_requested=lambda: False, finish_stop_requested=lambda: False,
        clear_unscoped_turn=lambda **_kw: None, handle_runtime_event=lambda _e: None,
        runtime_event_sink=SimpleNamespace(
            handle=lambda _e: None, record_agent_preparation=lambda *_a, **_kw: None, close=lambda: None,
            committed_assistant_ids=set(), stream_output_chars=4, stream_thinking_chars=0,
        ),
        live_store=SimpleNamespace(clear=lambda *_a: None, publish_completion_event=lambda *_a, **_kw: None),
        live_key="k", workspace_change_snapshot=None,
        restart_recovery={
            "restart_id": restart_id, "graph_id": "g1", "node_id": "codex_1",
            "session_id": session_id, "native_thread_id": "thr-1", "native_turn_id": "turn-1",
        },
    )


def test_session_resume_failure_during_codex_restart_recovery_raises_preservation_error(tmp_path):
    class _FailingClient:
        def is_alive(self): return True
        def close(self): return None
        def request(self, method, _params, **_kwargs):
            return {"data": [{"id": "gpt-5", "isDefault": True}], "nextCursor": None} if method == "model/list" else {}
        def start_thread_with_result(self, **_kwargs):
            raise CodexAppServerError("thread/resume failed: thread not found")

    class _FakeGateway:
        def register(self, _p, *, model=None): return SimpleNamespace(token="tok", base_url="http://127.0.0.1:1")
        def release(self, _t): return None

    manager = CodexSessionManager(gateway=_FakeGateway(), client_factory=lambda _cmd, **_kw: _FailingClient())
    state_path = str(tmp_path / THREAD_STATE_FILENAME)
    spec = CodexSessionSpec(
        session_key="k-resume-fail", provider_id="p1", model="gpt-5", command="codex",
        cwd=str(tmp_path), sandbox="workspace-write", state_path=state_path,
    )
    with pytest.raises(CodexRestartVerificationError) as exc_info:
        manager.run_turn(spec, "hi", restart_recovery={"native_thread_id": "thr-1", "native_turn_id": "turn-1"})
    assert exc_info.value.preserve_restart_checkpoint is True
    assert exc_info.value.evidence["stage"] == "session_resume"


def _make_exec_env(tmp_path, name: str, logic_fn):
    sub = tmp_path / name
    cache_dir, graphs_dir, config_path, state_file, tag_file = _seed_claimed_restart(sub, session_ids=["default"])
    core = SimpleNamespace(
        runtime_owner_id="owner-1", node_cancellations=SimpleNamespace(end=lambda *_a: None),
        runtime_events=SimpleNamespace(consume_context_fragments=lambda **_kw: []), peer_api=None, group_tasks=None,
    )
    coord = RestartRecoveryCoordinator(core, cache_dir=str(cache_dir), graphs_dir=str(graphs_dir))
    core.restart_recovery = coord
    runner = SimpleNamespace(
        core=core, _log_graph_event=lambda *_a, **_kw: None, _emit_runtime_event=lambda *_a, **_kw: None,
        _log_memory_persistence_error=lambda *_a, **_kw: None, _schedule_compaction=lambda **_kw: None,
        _schedule_temporary_receiver_cleanup=lambda **_kw: None, _runtime_events_available=lambda: False,
        _should_skip_propagation=lambda *_a: True, _run_node_logic_with_routes=logic_fn,
    )
    return sub, config_path, state_file, tag_file, coord, runner


def test_execute_node_turn_preserves_codex_checkpoint_on_generic_error_and_cancel(tmp_path, monkeypatch):
    monkeypatch.setattr("src.web_backend.node_execution.turn_executor.persist_delivered_message", lambda *_a: False)
    monkeypatch.setattr("src.web_backend.node_execution.turn_executor._handle_failure", lambda *_a: None)
    monkeypatch.setattr("src.web_backend.node_execution.turn_executor._handle_cancelled", lambda *_a: None)
    monkeypatch.setattr("src.web_backend.node_execution.post_execution.schedule_memory", lambda *_a: None)

    for mode, exc_to_raise in (("generic_error", RuntimeError("unexpected crash")), ("cancelled", CancellationRequested("stop"))):
        sub, config_path, _sf, _tf, coord, runner = _make_exec_env(
            tmp_path, mode, lambda *_a, _e=exc_to_raise, **_kw: (_ for _ in ()).throw(_e)
        )
        assert execute_node_turn(runner, _make_turn_state(config_path), str(sub)) is None
        records = coord.list_needs_verification_records()
        assert len(records) == 1 and records[0]["restart_id"] == "rst-1"
        assert records[0]["verification_evidence"]["native_turn_id"] == "turn-1"

    early_sub, config_path, _sf, _tf, coord_early, runner_early = _make_exec_env(tmp_path, "early_stop", lambda *_a, **_kw: {})
    st_early = _make_turn_state(config_path)
    st_early.stop_requested = lambda: True
    assert execute_node_turn(runner_early, st_early, str(early_sub)) is None
    assert len(coord_early.list_needs_verification_records()) == 1

    ok_logic = lambda *_a, **_kw: {"message": {"role": "assistant", "parts": [{"type": "text", "text": "done"}]}}
    for post_mode in ("post_stop", "persist_error", "persist_ok"):
        sub, config_path, state_file, tag_file, coord, runner = _make_exec_env(tmp_path, post_mode, ok_logic)
        codex_state_path = str(config_path.parent / THREAD_STATE_FILENAME)
        write_active_turn_state(codex_state_path, thread_id="thr-1", turn_id="turn-1", trace_id="trace-1")
        st = _make_turn_state(config_path)
        outcome = execute_node_turn(runner, st, str(sub))
        assert outcome is not None and outcome.deferred_codex_restart_recovery is True
        assert tag_file.exists() and state_file.exists()

        if post_mode == "post_stop":
            st.finish_stop_requested = lambda: True
            finalize_node_turn(runner, st, outcome, {}, threading.Event())
            assert len(coord.list_needs_verification_records()) == 1
            assert read_active_turn_state(codex_state_path)["active_turn_id"] == "turn-1"
        elif post_mode == "persist_error":
            st.persist_memory = lambda *_a: (_ for _ in ()).throw(
                NodeMemoryPersistenceError([NodeMemoryPersistenceFailure("memory", "p", "disk full")])
            )
            with pytest.raises(NodeMemoryPersistenceError):
                finalize_node_turn(runner, st, outcome, {}, threading.Event())
            assert len(coord.list_needs_verification_records()) == 1
            assert read_active_turn_state(codex_state_path)["active_turn_id"] == "turn-1"
        else:
            st.persist_memory = lambda *_a: None
            finalize_node_turn(runner, st, outcome, {}, threading.Event())
            assert coord.list_needs_verification_records() == []
            assert not tag_file.exists() and not state_file.exists()
            assert read_active_turn_state(codex_state_path)["active_turn_id"] == ""


def test_dual_session_quarantine_isolates_sibling_session_and_survives_new_capture(tmp_path):
    sid_a, sid_b = "a" * 32, "b" * 32
    cache_dir, graphs_dir, config_path, _sf, tag_file = _seed_claimed_restart(
        tmp_path, session_ids=[sid_a, sid_b], restart_id="rst-dual", owner_id="owner-1",
    )
    enqueued_graphs: list[str] = []
    core = SimpleNamespace(
        runtime_owner_id="owner-2",
        graph_runtime=SimpleNamespace(
            _ensure_graph_runner=lambda g: enqueued_graphs.append(g),
            _wake_graph_runner=lambda _g: None,
            _log_graph_event=lambda *_a, **_kw: None,
            _sanitize_graph_id=lambda g: g,
        ),
    )
    coord = RestartRecoveryCoordinator(core, cache_dir=str(cache_dir), graphs_dir=str(graphs_dir))

    # Session A fails verification -> quarantined; active tag retains ONLY session B.
    marked = coord.mark_node_recovery_needs_verification(
        {"restart_id": "rst-dual", "graph_id": "g1", "node_id": "codex_1", "session_id": sid_a},
        reason="turn A still running", evidence={"turn_id": "tA"},
    )
    assert marked["preserved"] is True
    assert json.loads(tag_file.read_text(encoding="utf-8"))["remaining_session_ids"] == [sid_b]

    # New owner recovers sibling session B without touching quarantined session A.
    res = coord.recover_pending_nodes()
    assert res["ok"] is True and res["recovered"] == 1
    assert enqueued_graphs == ["g1"]

    # Completing B cleans active tag; A's quarantine record remains intact.
    done_b = coord.complete_node_recovery({"restart_id": "rst-dual", "graph_id": "g1", "node_id": "codex_1", "session_id": sid_b})
    assert done_b["removed"] is True
    records = coord.list_needs_verification_records()
    assert len(records) == 1 and records[0]["session_id"] == sid_a

    # A brand-new capture on the same node MUST NOT overwrite or delete A's quarantine record.
    from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
    runtime_state_memory_store.replace(
        str(config_path), {"state": "working", "inflight": {"trace_id": "t-new", "payload": "new", "session_id": "default"}}
    )
    try:
        cap = coord.capture_running_nodes()
        assert cap["captured"] == 1
        records_after = coord.list_needs_verification_records()
        assert len(records_after) == 1 and records_after[0]["restart_id"] == "rst-dual"
    finally:
        runtime_state_memory_store.replace(str(config_path), {"state": "idle"})


def test_restart_evidence_rejects_empty_traces_missing_snapshot_id_and_surfaces_read_errors(tmp_path):
    node_dir = tmp_path / "g1" / "codex_1"
    node_dir.mkdir(parents=True)
    config_path = str(node_dir / "config.json")
    state_path = node_dir / THREAD_STATE_FILENAME
    write_active_turn_state(str(state_path), thread_id="thr-1", turn_id="turn-1", trace_id="")
    tag = {"restart_id": "r1", "graph_id": "g1", "node_id": "codex_1", "node_type_id": "codex_node"}
    ckpt = {
        "schema_version": 1, "restart_id": "r1", "created_at": "2026-01-01T00:00:00+00:00",
        "graph_id": "g1", "node_id": "codex_1", "node_type_id": "codex_node",
        "runtime_state": {"inflight": {"trace_id": "", "payload": "hi", "session_id": "default"}},
    }
    # Both traces empty MUST NOT attach stale native turn IDs.
    pending = build_restart_pending_messages(config_path, tag, ckpt, ["default"], {"pending": []}, "o2")
    assert "native_turn_id" not in pending[0]["_restart_recovery"]

    # Corrupted codex_session.json must surface lookup error instead of silent {}.
    state_path.write_text("{not-json", encoding="utf-8")
    pending_err = build_restart_pending_messages(config_path, tag, ckpt, ["default"], {"pending": []}, "o2")
    assert "native_turn_lookup_error" in pending_err[0]["_restart_recovery"]

    # Snapshot missing 'id' must fail expected_thread_id check.
    with pytest.raises(CodexAppServerError, match="thread mismatch"):
        reconcile_restart_recovery(
            {"turns": [{"id": "turn-1", "status": "completed", "items": [{"type": "agentMessage", "text": "x"}]}]},
            target_turn_id="turn-1", expected_thread_id="thr-1", error_type=CodexAppServerError,
        )


def test_a1_capability_cache_scopes_by_thread_names_and_rejects_stale_in_flight_writeback():
    calls: list[dict] = []
    manager_ref: dict[str, CodexSessionManager] = {}
    trigger_invalidation = {"active": False}

    class _Client:
        def is_alive(self):
            return True

        def close(self):
            return None

        def request(self, method, params, **_kwargs):
            calls.append({"method": method, "params": dict(params)})
            if method == "model/list":
                return {"data": [{"id": "gpt-5", "isDefault": True}], "nextCursor": None}
            if trigger_invalidation["active"]:
                trigger_invalidation["active"] = False
                manager_ref["m"].invalidate_capabilities(command="codex")
            tid = params.get("threadId", "")
            req_names = params.get("names") or ["default"]
            return {"states": [[name, f"stage-{tid}", True, False] for name in req_names], "nextCursor": None}

    manager = CodexSessionManager(gateway=SimpleNamespace(), client_factory=lambda _cmd: _Client())
    manager_ref["m"] = manager

    c_a = manager.inspect_capabilities("codex", thread_id="tA", feature_names=["A"])
    c_b = manager.inspect_capabilities("codex", thread_id="tB", feature_names=["B"])
    assert c_a.experimental_features[0]["name"] == "A" and c_a.experimental_features[0]["stage"] == "stage-tA"
    assert c_b.experimental_features[0]["name"] == "B" and c_b.experimental_features[0]["stage"] == "stage-tB"
    assert len([c for c in calls if c["method"] == "experimentalFeature/list"]) == 2

    # Invalidation mid-probe must prevent stale result from populating the cache.
    trigger_invalidation["active"] = True
    manager.inspect_capabilities("codex", thread_id="tC", feature_names=["C"])
    manager.inspect_capabilities("codex", thread_id="tC", feature_names=["C"])
    assert len([c for c in calls if c["method"] == "experimentalFeature/list" and c["params"].get("threadId") == "tC"]) == 2

    # Single-use iterator feature_names must NOT be exhausted between cache lookup, RPC, and cache put.
    c_iter = manager.inspect_capabilities("codex", thread_id="tD", feature_names=iter(["D"]))
    assert c_iter.experimental_features[0]["name"] == "D"
    d_calls = [c for c in calls if c["method"] == "experimentalFeature/list" and c["params"].get("threadId") == "tD"]
    assert d_calls[-1]["params"].get("names") == ["D"]
    # Unfiltered query must NOT hit the ["D"] subset cache entry.
    manager.inspect_capabilities("codex", thread_id="tD", feature_names=None)
    assert len([c for c in calls if c["method"] == "experimentalFeature/list" and c["params"].get("threadId") == "tD"]) == 2


def test_reattach_never_misattributes_trace_before_steer_and_updates_id_on_new_turn(tmp_path):
    state_path = str(tmp_path / THREAD_STATE_FILENAME)
    write_active_turn_state(state_path, thread_id="thr-1", turn_id="turn-OLD", trace_id="trace-A")

    # Path A: Disconnect BEFORE turn/steer confirms -> codex_session.json MUST remain turn-OLD / trace-A.
    notifs: queue.Queue = queue.Queue()

    class _DisconnectBeforeSteer:
        _notifications = notifs
        def _raise_if_exited(self): return None
        def request(self, method, _params, **_kw):
            if method == "turn/steer":
                raise CodexAppServerError("socket dropped before steer ack")
            raise AssertionError(method)

    snap_old = {"id": "thr-1", "turns": [{"id": "turn-OLD", "status": "inProgress", "items": []}]}
    with pytest.raises(CodexAppServerError, match="socket dropped"):
        reattach_active_turn(
            _DisconnectBeforeSteer(), "thr-1", snap_old, text="msg B", error_type=CodexAppServerError,
            event_handler=None, cancel_source=None, consume_user_inputs=None,
            on_turn_started=lambda tid: write_active_turn_state(state_path, thread_id="thr-1", turn_id=tid, trace_id="trace-B"),
        )
    assert read_active_turn_state(state_path) == {"thread_id": "thr-1", "active_turn_id": "turn-OLD", "active_trace_id": "trace-A"}

    # Path B: turn/steer returns -32600 (OLD completed), turn/start launches NEW -> codex_session.json updates to NEW/trace-B.
    notifs_b: queue.Queue = queue.Queue()
    disconnected = {"flag": False}

    class _SteerRefusedThenNewTurnDisconnects:
        _notifications = notifs_b
        def _raise_if_exited(self):
            if disconnected["flag"]:
                raise CodexAppServerError("disconnected while NEW inProgress")
        def read_thread(self, _tid):
            return {"id": "thr-1", "turns": [{"id": "turn-OLD", "status": "completed"}]}
        def request(self, method, _params, **_kw):
            if method == "turn/steer":
                notifs_b.put({"method": "turn/completed", "params": {"threadId": "thr-1", "turn": {"id": "turn-OLD", "status": "completed"}}})
                raise CodexAppServerError("stale", rpc_error={"code": -32600})
            if method == "turn/start":
                disconnected["flag"] = True
                return {"turn": {"id": "turn-NEW"}}
            raise AssertionError(method)

    with pytest.raises(CodexAppServerError, match="NEW inProgress"):
        reattach_active_turn(
            _SteerRefusedThenNewTurnDisconnects(), "thr-1", snap_old, text="msg B", error_type=CodexAppServerError,
            event_handler=None, cancel_source=None, consume_user_inputs=None,
            on_turn_started=lambda tid: write_active_turn_state(state_path, thread_id="thr-1", turn_id=tid, trace_id="trace-B"),
        )
    assert read_active_turn_state(state_path) == {"thread_id": "thr-1", "active_turn_id": "turn-NEW", "active_trace_id": "trace-B"}


def test_quarantine_crash_idempotency_and_node_type_change_rejection(tmp_path):
    sid_a, sid_b = "a" * 32, "b" * 32
    cache_dir, graphs_dir, config_path, _sf, tag_file = _seed_claimed_restart(
        tmp_path, session_ids=[sid_a, sid_b], restart_id="rst-crash", owner_id="owner-1",
    )
    enqueued_pending = []
    core = SimpleNamespace(
        runtime_owner_id="owner-2",
        graph_runtime=SimpleNamespace(
            _ensure_graph_runner=lambda _g: None, _wake_graph_runner=lambda _g: None,
            _log_graph_event=lambda *_a, **kw: enqueued_pending.append(kw), _sanitize_graph_id=lambda g: g,
        ),
    )
    coord = RestartRecoveryCoordinator(core, cache_dir=str(cache_dir), graphs_dir=str(graphs_dir))
    # Simulate crash AFTER quarantine file for A was written, BEFORE active tag dropped A.
    quarantine_a = cache_dir / "restart" / "needs_verification" / f"rst-crash_g1_codex_1_{sid_a}.json"
    quarantine_a.parent.mkdir(parents=True, exist_ok=True)
    quarantine_a.write_text(json.dumps({"status": "needs_verification", "session_id": sid_a}), encoding="utf-8")

    res = coord.recover_pending_nodes()
    assert res["ok"] is True and res["recovered"] == 1
    assert json.loads(tag_file.read_text(encoding="utf-8"))["remaining_session_ids"] == [sid_b]

    # Changing config.json node type from codex_node -> agent_node must fail recovery instead of enqueuing.
    sub2 = tmp_path / "type_change"
    c2, g2, cfg2, _sf2, _tf2 = _seed_claimed_restart(sub2, session_ids=["default"], restart_id="rst-tc", owner_id="owner-1")
    cfg2.write_text(json.dumps({"node_id": "codex_1", "type_id": "agent_node"}), encoding="utf-8")
    coord2 = RestartRecoveryCoordinator(core, cache_dir=str(c2), graphs_dir=str(g2))
    res2 = coord2.recover_pending_nodes()
    assert res2["ok"] is False and res2["recovered"] == 0 and "node type changed" in res2["failures"][0]["error"]
