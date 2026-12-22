"""Regression tests for non-Codex pre-execution recovery, post-execution errors, atomic quarantine, and MCP schema edges."""
from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

from nodes.codex_node.runtime.thread_state import THREAD_STATE_FILENAME, read_active_turn_state, write_active_turn_state
from src.mcp.mcp_task_schema import is_valid_requested_schema, parse_mrtr_request_spec, validate_against_requested_schema
from src.node_storage.node_session_store import SessionNotFound
from src.web_backend.node_execution.post_execution import finalize_node_turn
from src.web_backend.node_execution.turn_executor import complete_codex_restart_recovery, execute_node_turn
from src.web_backend.restart_recovery import RestartRecoveryCoordinator


def _seed_node_restart(tmp_path, *, type_id: str, session_id: str = "default", restart_id: str = "rst-1"):
    cache_dir = tmp_path / "cache"
    graphs_dir = tmp_path / "graphs"
    node_dir = graphs_dir / "g1" / "n1"
    node_dir.mkdir(parents=True, exist_ok=True)
    config_path = node_dir / "config.json"
    config_path.write_text(json.dumps({"node_id": "n1", "type_id": type_id}), encoding="utf-8")
    checkpoint = {
        "schema_version": 1, "kind": "agentpark_restart_checkpoint", "restart_id": restart_id,
        "graph_id": "g1", "node_id": "n1", "node_type_id": type_id,
        "created_at": "2026-01-01T00:00:00+00:00", "config_relative_path": "g1/n1/config.json",
        "runtime_state": {"state": "working", "inflight": {"trace_id": "tr-1", "payload": "hi", "session_id": session_id}},
    }
    state_file = cache_dir / "restart" / "state" / f"{restart_id}_g1_n1.json"
    tag_file = cache_dir / "restart" / "g1_n1.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(checkpoint), encoding="utf-8")
    tag_file.write_text(
        json.dumps({
            "schema_version": 1, "kind": "agentpark_restart_tag", "restart_id": restart_id,
            "graph_id": "g1", "node_id": "n1", "node_type_id": type_id,
            "status": "claimed", "claimed_by_runtime_owner_id": "owner-1",
            "state_path": f"state/{restart_id}_g1_n1.json", "config_relative_path": "g1/n1/config.json",
        }),
        encoding="utf-8",
    )
    return cache_dir, graphs_dir, config_path, state_file, tag_file


def _make_state(config_path, *, type_id: str, session_id: str = "default", restart_id: str = "rst-1"):
    return SimpleNamespace(
        safe_graph_id="g1", entry="n1", type_id=type_id, depth=0, link_id="", uses_node_goal=False, visited=[],
        config_path=str(config_path), messages_path=str(config_path.parent / "messages.json"),
        cfg={"type_id": type_id, "provider_id": "p1"}, trace_id="tr-1", session_id=session_id, source="chat",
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
            "restart_id": restart_id, "graph_id": "g1", "node_id": "n1",
            "session_id": session_id, "native_thread_id": "thr-1", "native_turn_id": "turn-1",
        },
    )


@pytest.mark.parametrize("type_id", ["agent_node", "acp_agent_node"])
@pytest.mark.parametrize("failure_mode", ["persist_input_error", "early_stop"])
def test_non_codex_pre_execution_failure_or_stop_preserves_tag_and_state(tmp_path, monkeypatch, type_id, failure_mode):
    monkeypatch.setattr("src.web_backend.node_execution.turn_executor._handle_failure", lambda *_a: None)
    monkeypatch.setattr("src.web_backend.node_execution.turn_executor._handle_cancelled", lambda *_a: None)
    if failure_mode == "persist_input_error":
        monkeypatch.setattr(
            "src.web_backend.node_execution.turn_executor.persist_delivered_message",
            lambda *_a: (_ for _ in ()).throw(OSError("disk busy")),
        )
    else:
        monkeypatch.setattr("src.web_backend.node_execution.turn_executor.persist_delivered_message", lambda *_a: False)

    cache_dir, graphs_dir, config_path, state_file, tag_file = _seed_node_restart(tmp_path, type_id=type_id)
    events: list[str] = []
    core = SimpleNamespace(
        runtime_owner_id="owner-1", node_cancellations=SimpleNamespace(end=lambda *_a: None),
        runtime_events=SimpleNamespace(consume_context_fragments=lambda **_kw: []), peer_api=None, group_tasks=None,
    )
    coord = RestartRecoveryCoordinator(core, cache_dir=str(cache_dir), graphs_dir=str(graphs_dir))
    core.restart_recovery = coord
    runner = SimpleNamespace(
        core=core, _log_graph_event=lambda _g, ev, **_kw: events.append(ev),
        _emit_runtime_event=lambda *_a, **_kw: None, _runtime_events_available=lambda: False,
        _run_node_logic_with_routes=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not run")),
    )
    st = _make_state(config_path, type_id=type_id)
    if failure_mode == "early_stop":
        st.stop_requested = lambda: True

    assert execute_node_turn(runner, st, str(tmp_path)) is None
    assert tag_file.exists() and state_file.exists()
    assert coord.list_needs_verification_records() == []
    assert "restart_recovery_completed" not in events


def test_complete_codex_recovery_requires_matched_and_logs_clear_errors(tmp_path, monkeypatch):
    cache_dir, graphs_dir, config_path, _sf, _tf = _seed_node_restart(tmp_path, type_id="codex_node")
    state_path = str(config_path.parent / THREAD_STATE_FILENAME)
    write_active_turn_state(state_path, thread_id="thr-1", turn_id="turn-1", trace_id="tr-1")

    events: list[str] = []
    # 1. restart_id mismatch -> matched=False -> active_turn_id MUST remain intact.
    core = SimpleNamespace(runtime_owner_id="owner-1")
    coord = RestartRecoveryCoordinator(core, cache_dir=str(cache_dir), graphs_dir=str(graphs_dir))
    core.restart_recovery = coord
    runner = SimpleNamespace(core=core, _log_graph_event=lambda _g, ev, **_kw: events.append(ev))
    st_wrong = _make_state(config_path, type_id="codex_node", restart_id="rst-other")
    complete_codex_restart_recovery(runner, st_wrong)
    assert read_active_turn_state(state_path)["active_turn_id"] == "turn-1"

    # 2. complete_node_recovery raises OSError -> active_turn_id MUST remain intact.
    bad_runner = SimpleNamespace(
        core=SimpleNamespace(restart_recovery=SimpleNamespace(complete_node_recovery=lambda _r: (_ for _ in ()).throw(OSError("io")))),
        _log_graph_event=lambda _g, ev, **_kw: events.append(ev),
    )
    complete_codex_restart_recovery(bad_runner, _make_state(config_path, type_id="codex_node"))
    assert read_active_turn_state(state_path)["active_turn_id"] == "turn-1"

    # 3. matched=True but clear_active_turn_state raises OSError -> explicitly logged (never swallowed).
    monkeypatch.setattr(
        "nodes.codex_node.runtime.thread_state.clear_active_turn_state",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("lock denied")),
    )
    complete_codex_restart_recovery(runner, _make_state(config_path, type_id="codex_node"))
    assert "codex_active_turn_clear_failed" in events


def test_post_execution_session_not_found_quarantines_codex_checkpoint_and_atomic_last_session_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr("src.web_backend.node_execution.turn_executor.persist_delivered_message", lambda *_a: False)
    monkeypatch.setattr("src.web_backend.node_execution.post_execution.schedule_memory", lambda *_a: None)
    monkeypatch.setattr(
        "src.web_backend.node_execution.post_execution.record_session_completion",
        lambda *_a: (_ for _ in ()).throw(SessionNotFound("missing session metadata")),
    )

    cache_dir, graphs_dir, config_path, _sf, _tf = _seed_node_restart(tmp_path, type_id="codex_node")
    codex_state_path = str(config_path.parent / THREAD_STATE_FILENAME)
    write_active_turn_state(codex_state_path, thread_id="thr-1", turn_id="turn-1", trace_id="tr-1")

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
        _should_skip_propagation=lambda *_a: True,
        _run_node_logic_with_routes=lambda *_a, **_kw: {"message": {"role": "assistant", "parts": [{"type": "text", "text": "ok"}]}},
    )
    st = _make_state(config_path, type_id="codex_node")
    st.persist_memory = lambda *_a: None
    outcome = execute_node_turn(runner, st, str(tmp_path))
    assert outcome is not None and outcome.deferred_codex_restart_recovery is True
    with pytest.raises(SessionNotFound):
        finalize_node_turn(runner, st, outcome, {}, threading.Event())
    assert len(coord.list_needs_verification_records()) == 1
    assert read_active_turn_state(codex_state_path)["active_turn_id"] == "turn-1"

    # Simulate crash AFTER state_path removed and BEFORE completed tag removed on last-session quarantine.
    sub2 = tmp_path / "interrupted_delete"
    c2, g2, _cfg2, sf2, tf2 = _seed_node_restart(sub2, type_id="codex_node", restart_id="rst-del")
    coord2 = RestartRecoveryCoordinator(SimpleNamespace(runtime_owner_id="owner-2", graph_runtime=SimpleNamespace()), cache_dir=str(c2), graphs_dir=str(g2))
    orig_remove = coord2._remove_file
    def fail_on_tag(path: str) -> None:
        if path == str(tf2):
            raise OSError("power loss before tag delete")
        orig_remove(path)
    coord2._remove_file = fail_on_tag
    with pytest.raises(OSError, match="power loss"):
        coord2.mark_node_recovery_needs_verification(
            {"restart_id": "rst-del", "graph_id": "g1", "node_id": "n1", "session_id": "default"},
            reason="unverified", evidence={},
        )
    # Tag was marked 'completed' before state delete, so next owner cleans it cleanly without 'file not found' error.
    coord2._remove_file = orig_remove
    res = coord2.recover_pending_nodes()
    assert res["ok"] is True and res["completed_cleaned"] == 1 and res["recovered"] == 0
    assert not tf2.exists() and len(coord2.list_needs_verification_records()) == 1


def test_mcp_task_schema_enforces_format_parameter_types_and_recursive_branch_validation():
    email_schema = {"type": "object", "required": ["addr"], "properties": {"addr": {"type": "string", "format": "email"}}}
    assert validate_against_requested_schema({"addr": "other"}, email_schema) is False
    assert validate_against_requested_schema({"addr": "dev@example.com"}, email_schema) is True

    uri_date_schema = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "format": "uri"},
            "day": {"type": "string", "format": "date"},
            "ts": {"type": "string", "format": "date-time"},
        },
    }
    assert validate_against_requested_schema({"url": "https://example.com/a", "day": "2026-12-22", "ts": "2026-12-22T10:00:00Z"}, uri_date_schema) is True
    assert validate_against_requested_schema({"url": "not-a-url"}, uri_date_schema) is False
    assert validate_against_requested_schema({"day": "2026-99-99"}, uri_date_schema) is False

    # Unsupported format, malformed minLength='3', and unknown keyword inside anyOf branch MUST all fail closed.
    for bad_schema in (
        {"type": "object", "properties": {"x": {"type": "string", "format": "unsupported-fmt"}}},
        {"type": "object", "properties": {"x": {"type": "string", "minLength": "3"}}},
        {"type": "object", "properties": {"x": {"anyOf": [{"type": "string"}, {"type": "string", "unknownKey": True}]}}},
    ):
        assert is_valid_requested_schema(bad_schema) is False
        assert validate_against_requested_schema({"x": "hello"}, bad_schema) is False
        supported, _, _ = parse_mrtr_request_spec({"method": "elicitation/create", "params": {"requestedSchema": bad_schema}})
        assert supported is False
