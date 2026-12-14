from pathlib import Path
from threading import Barrier, Event

import pytest

from src.message_protocol import build_text_envelope, envelope_text
from src.web_backend import graph_node_execution
from src.node_storage import runtime_paths
from src.web_backend.graph_runner_runtime import _GraphRunnerWakeSignal
from src.web_backend.graph_runner_state import GraphExecutor, GraphRunnerState
from src.node_storage.node_config_service import node_config_service
from src.node_storage.node_session_store import list_sessions
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from tests.test_node_message_queue import queue_app


@pytest.mark.parametrize("node_type", ["agent_node", "codex_node", "echo_node"])
def test_two_link_deliveries_with_one_trace(queue_app, monkeypatch, node_type):
    _, app, path = queue_app
    core = app.state.test_core
    runtime = core.graph_runtime
    events = []
    monkeypatch.setattr(core.graph_events, "publish", lambda graph_id, event: events.append((graph_id, event)))
    node_config_service.patch_persistent_fields(path, {"type_id": node_type})
    runtime_state_memory_store.replace(path, {"state": "idle"})
    deliveries = [
        {"target_graph_id": "work", "to_id": "node", "target_cfg_path": path,
         "from_node": "upstream", "next_depth": 1, "route_output_index": 0,
         "to_input_index": 0, "link_id": "shared-link", "route_payload": build_text_envelope(text)}
        for text in ("first", "second")
    ]
    runtime._enqueue_graph_tasks(deliveries, "work", "upstream", "shared-trace", ["upstream"])
    pending = runtime_state_memory_store.snapshot(path)["pending"]
    assert len(pending) == 2
    assert all(item["trace_id"] == "shared-trace" and item["source"] == "propagate" for item in pending)
    if node_type == "echo_node":
        assert all("session_id" not in item for item in pending)
        assert [row["id"] for row in list_sessions(path)] == ["default"]
        return

    targets = {envelope_text(item["payload"]): item["session_id"] for item in pending}
    assert len(set(targets.values())) == 2
    assert set(targets.values()) == {s["id"] for s in list_sessions(path)} - {"default"}
    assert {event["session_id"] for graph, event in events
            if graph == "work" and event["event"] == "node_session_enqueued"} == set(targets.values())
    simultaneous = Barrier(2)

    def run(_nodes, _kind, message, context, *, persist_input):
        text = envelope_text(message)
        assert context["session_id"] == targets[text]
        assert not context["uses_node_goal"]
        simultaneous.wait(timeout=5)
        return {"message": build_text_envelope(text), "routes": []}

    monkeypatch.setattr(graph_node_execution, "_run_node_logic_with_routes", run)
    monkeypatch.setattr(runtime_paths, "_get_nodes_dir", lambda: "test-nodes")
    monkeypatch.setattr(runtime, "_ensure_node_runtime_ports", lambda _graph, _node, _path, cfg: cfg)
    runner = GraphRunnerState(None, Event(), _GraphRunnerWakeSignal(), GraphExecutor("work"))
    runtime._run_scheduler_batch("work", runner)
    for task in runner.active_tasks.values():
        task.future.result(timeout=10)
    alerts = [event for _, event in events if event["event"] == "work_persisted_alert"]
    assert {event["session_id"] for event in alerts} == set(targets.values())
    assert len({event["alert_id"] for event in alerts}) == 2
    for text, session_id in targets.items():
        history = (Path(path).parent / "sessions" / session_id / "messages.jsonl").read_text(encoding="utf-8")
        assert text in history
        assert all(other not in history for other in targets if other != text)
    assert not (Path(path).parent / "messages.jsonl").exists()


def test_external_event_opens_a_session_in_the_receiving_graph(queue_app, monkeypatch):
    _, app, path = queue_app
    core = app.state.test_core
    task = {"target_graph_id": "work", "to_id": "node", "target_cfg_path": path,
            "from_node": "receiver", "next_depth": 1, "route_output_index": 0,
            "to_input_index": 1, "event_key": "build"}
    monkeypatch.setattr(core.graph_runtime, "_collect_event_dispatch_tasks", lambda **params: [
        {**task, "route_payload": params["route_payload"]},
    ])
    result = core.graph_api.emit_event_by_key({"graph_id": "other", "event_key": "build", "payload": "build complete"})
    assert result["queued"] == 1
    item, = runtime_state_memory_store.snapshot(path)["pending"]
    assert item["from"] == "receiver" and item["source"] == "event_dispatch_external"
    assert item["to_input_index"] == 1 and item["trace_id"] == result["trace_id"]
    assert item["session_id"] != "default"
    assert list_sessions(path)[1]["id"] == item["session_id"]
