import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event

from fastapi.testclient import TestClient
import pytest

from src.message_protocol import build_text_envelope, envelope_text
from src.node_storage import runtime_paths
from src.node_storage.node_config_service import node_config_service
from src.node_storage.node_session_store import DEFAULT_SESSION_ID, create_session, list_sessions, write_session
from src.runtime_events.event_config_store import default_event_config
from src.runtime_events.event_registry import EventConfigError
from src.runtime_events.existing_node_dispatch import ACTION
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from src.web_backend import graph_node_execution
from src.web_backend.graph_runner_runtime import _GraphRunnerWakeSignal
from src.web_backend.graph_runner_state import GraphExecutor, GraphRunnerState
from tests.test_node_message_queue import queue_app
from tests.test_node_session_management import archive, create


def draft(client, session, text=None, *, attachments=None):
    url = f"/api/nodes/instances/node/sessions/{session}/draft?graph_id=work"
    current = client.get(url).raise_for_status().json()
    if text is None:
        return current
    body = {"revision": current["revision"], "draft": {"text": text, "attachments": attachments or [], "skills": []}}
    return client.put(url, json=body).raise_for_status().json()


def configure(app, path, params, *, target="node", trace_event="WorkPersisted"):
    source_dir = Path(path).parent.with_name("source")
    source_dir.mkdir(exist_ok=True)
    (source_dir / "config.json").write_text(json.dumps({"node_id": "source", "graph_id": "work", "type_id": "agent_node"}), encoding="utf-8")
    config = default_event_config()
    config["rules"] = {trace_event: {"work": {"source": [
        {"action": ACTION, "target": target, "params": {"graph_id": "work", **params}},
    ]}}}
    domain = app.state.test_core.runtime_events
    domain.registry._active = domain.registry.compile(config, strict_sources=True)
    return domain


def emit(domain, trace="original", *, event="WorkPersisted", chain=(), preview="已落盘的回复"):
    return domain.emit(event=event, graph_id="work", node_id="source", node_type_id="agent_node", trace_id=trace,
                       delivery_chain=chain, payload={"session_id": "source-session", "final_message_preview": preview})


@pytest.mark.parametrize(("custom", "include"), [("请复查", True), ("", True), ("只发送自定义内容", False)])
def test_specified_content_uses_existing_node(queue_app, custom, include):
    _, app, path = queue_app
    result = emit(configure(app, path, {"mode": "message", "message": custom, "include_persisted": include}))
    assert not result["errors"]
    [item] = runtime_state_memory_store.snapshot(path)["pending"]
    text = envelope_text(item["payload"])
    if custom:
        assert text.startswith(custom)
    if not include:
        assert text == custom
    else:
        assert "Node persisted: work/source" in text and "已落盘的回复" in text and "source-session" in text
        if not custom:
            assert text.startswith("Node persisted:")
    assert item["delivery"] == "queue"
    assert item["trace_id"] != "original"
    assert item["session_id"] != DEFAULT_SESSION_ID
    sessions = {row["id"]: row for row in list_sessions(path)}
    assert item["session_id"] in sessions
    expected_preview = "已落盘的回复" if include else custom
    assert sessions[item["session_id"]]["title"] == f"来自 source · {expected_preview}"


@pytest.mark.parametrize("node_type", ["agent_node", "codex_node", "acp_agent_node", "echo_node"])
def test_repeated_message_events_open_distinct_sessions_and_run_in_parallel(queue_app, monkeypatch, node_type):
    _, app, path = queue_app
    core = app.state.test_core
    runtime = core.graph_runtime
    events = []
    monkeypatch.setattr(core.graph_events, "publish", lambda graph_id, event: events.append((graph_id, event)))
    node_config_service.patch_persistent_fields(path, {"type_id": node_type})
    runtime_state_memory_store.replace(path, {"state": "idle"})
    domain = configure(app, path, {"mode": "message", "message": "请审查本次落盘改动", "include_persisted": True})

    first = emit(domain, trace="trace-1", preview="第一次落盘修改")
    second = emit(domain, trace="trace-2", preview="第二次落盘修改")
    assert not first["errors"] and not second["errors"]
    pending = runtime_state_memory_store.snapshot(path)["pending"]
    assert len(pending) == 2

    if node_type == "echo_node":
        assert all("session_id" not in item for item in pending)
        assert [row["id"] for row in list_sessions(path)] == [DEFAULT_SESSION_ID]
        return

    targets = {}
    for item in pending:
        text = envelope_text(item["payload"])
        label = "第一次落盘修改" if "第一次落盘修改" in text else "第二次落盘修改"
        targets[label] = item["session_id"]
    assert len(set(targets.values())) == 2
    assert DEFAULT_SESSION_ID not in targets.values()
    sessions = {row["id"]: row for row in list_sessions(path)}
    assert set(targets.values()) == set(sessions.keys()) - {DEFAULT_SESSION_ID}
    for label, sid in targets.items():
        assert sessions[sid]["title"] == f"来自 source · {label}"
        assert not sessions[sid].get("accepts_implicit")
    assert {
        event["session_id"]
        for graph, event in events
        if graph == "work" and event["event"] == "node_session_enqueued"
    } == set(targets.values())

    simultaneous = Barrier(2)

    def run(_nodes, _kind, message, context, *, persist_input):
        text = envelope_text(message)
        label = "第一次落盘修改" if "第一次落盘修改" in text else "第二次落盘修改"
        assert context["session_id"] == targets[label]
        assert not context["uses_node_goal"]
        simultaneous.wait(timeout=5)
        return {"message": build_text_envelope(f"done:{label}"), "routes": []}

    monkeypatch.setattr(graph_node_execution, "_run_node_logic_with_routes", run)
    monkeypatch.setattr(runtime_paths, "_get_nodes_dir", lambda: "test-nodes")
    monkeypatch.setattr(runtime, "_ensure_node_runtime_ports", lambda _graph, _node, _path, cfg: cfg)
    runner = GraphRunnerState(None, Event(), _GraphRunnerWakeSignal(), GraphExecutor("work"))
    runtime._run_scheduler_batch("work", runner)
    assert len(runner.active_tasks) == 2
    for task in runner.active_tasks.values():
        task.future.result(timeout=10)

    alerts = [event for _, event in events if event["event"] == "work_persisted_alert"]
    assert {event["session_id"] for event in alerts} == set(targets.values())
    for label, sid in targets.items():
        history = (Path(path).parent / "sessions" / sid / "messages.jsonl").read_text(encoding="utf-8")
        assert label in history and f"done:{label}" in history
        assert all(other not in history for other in targets if other != label)


def test_message_event_ignores_implicit_session_when_default_is_deleted(queue_app):
    _, app, path = queue_app
    node_config_service.patch_persistent_fields(path, {"type_id": "acp_agent_node"})
    write_session(path, {"id": DEFAULT_SESSION_ID, "archived": True, "deleted": True})
    implicit = create_session(path, "已有隐式会话", accepts_implicit=True)
    domain = configure(app, path, {"mode": "message", "message": "审查代码", "include_persisted": True})

    assert not emit(domain, trace="t-1", preview="改动A")["errors"]
    assert not emit(domain, trace="t-2", preview="改动B")["errors"]
    pending = runtime_state_memory_store.snapshot(path)["pending"]
    session_ids = [item["session_id"] for item in pending]
    assert len(set(session_ids)) == 2
    assert implicit["id"] not in session_ids
    assert DEFAULT_SESSION_ID not in session_ids


def test_stopped_node_rejects_message_event_without_creating_session(queue_app):
    _, app, path = queue_app
    node_config_service.patch_persistent_fields(path, {"type_id": "acp_agent_node"})
    runtime_state_memory_store.replace(path, {"state": "stop"})
    domain = configure(app, path, {"mode": "message", "message": "审查代码", "include_persisted": True})

    before = [row["id"] for row in list_sessions(path)]
    result = emit(domain, trace="t-stop")
    assert "node is stopped" in result["errors"][0]
    assert [row["id"] for row in list_sessions(path)] == before


def test_sends_each_nonempty_active_draft_and_consumes_only_admitted_revision(queue_app):
    client, app, path = queue_app
    second, blank, archived = (create(client, label) for label in ("Second", "Blank", "Archived"))
    attachment = {"uri": "assets/note.md", "name": "note.md", "kind": "doc", "mime": "text/markdown", "source": "node-session"}
    first = draft(client, "default", "第一个会话", attachments=[attachment])
    draft(client, second, "第二个会话")
    draft(client, blank, " \n\t", attachments=[attachment])
    draft(client, archived, "归档草稿")
    archive(client, archived)
    domain = configure(app, path, {"mode": "drafts"})
    assert not emit(domain)["errors"]
    items = {item["session_id"]: item for item in runtime_state_memory_store.snapshot(path)["pending"]}
    assert items.keys() == {"default", second}
    assert "第一个会话" in envelope_text(items["default"]["payload"])
    assert items["default"]["payload"]["parts"][1]["resource"]["uri"] == attachment["uri"]
    assert envelope_text(items[second]["payload"]) == "第二个会话"
    assert draft(client, "default")["draft"]["text"] == draft(client, second)["draft"]["text"] == ""
    assert draft(client, blank)["draft"]["text"] == " \n\t"
    assert draft(client, archived)["draft"]["text"] == "归档草稿"
    assert client.post("/api/graphs/work/emit", json={"from_id": "node", "session_id": "default", "draft_revision": first["revision"]}).status_code == 409
    draft(client, second, "下一轮")
    assert not emit(domain, "next")["deduped"]
    assert len(runtime_state_memory_store.snapshot(path)["pending"]) == 3


def test_existing_node_loop_is_reported_and_stopped_send_preserves_draft(queue_app):
    client, app, path = queue_app
    draft(client, "default", "保留草稿")
    domain = configure(app, path, {"mode": "drafts"})
    assert "loop" in emit(domain, chain=("runtime-event:work/node",))["errors"][0]
    runtime_state_memory_store.replace(path, {"state": "stop"})
    assert "node is stopped" in emit(domain, "after-stop")["errors"][0]
    assert draft(client, "default")["draft"]["text"] == "保留草稿"


def test_delivery_accepts_a_node_in_another_graph(queue_app):
    _, app, path = queue_app
    receiver = Path(path).parents[2] / "review" / "Other" / "config.json"
    receiver.parent.mkdir(parents=True)
    receiver.write_text(json.dumps({"node_id": "Other", "graph_id": "review", "type_id": "agent_node"}), encoding="utf-8")
    domain = configure(app, path, {"graph_id": "review", "mode": "message", "message": "跨图检查"}, target="Other")
    result = emit(domain)
    assert result["executed"] == 1 and not result["errors"]
    assert not runtime_state_memory_store.snapshot(path).get("pending")
    [item] = runtime_state_memory_store.snapshot(str(receiver))["pending"]
    assert envelope_text(item["payload"]) == "跨图检查"


def test_deleted_delivery_target_leaves_an_inactive_rule_with_a_warning(queue_app):
    _, app, path = queue_app
    domain = configure(app, path, {"mode": "message", "message": "check"}, target="missing")
    assert "target node not found" in domain.registry.active().warnings[0]
    assert emit(domain)["matched"] == 0


def test_draft_send_is_atomic_against_second_sender_and_owner_only(queue_app):
    client, app, path = queue_app
    saved = draft(client, "default", "发送一次")
    remote = TestClient(app, client=("10.0.0.8", 12345))
    send = {"from_id": "node", "session_id": "default", "draft_revision": saved["revision"]}
    assert remote.get("/api/nodes/instances/node/sessions/default/draft?graph_id=work").status_code == 403
    assert remote.post("/api/graphs/work/emit", json=send).status_code == 403
    assert remote.post("/api/events/apply", json={}).status_code == 403
    assert remote.get("/memories/work/node/composer-draft.json").status_code == 404
    assert remote.get("/api/files/read", params={"path": str(Path(path).with_name("composer-draft.json"))}).status_code == 404
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda _: client.post("/api/graphs/work/emit", json=send).status_code, range(2))) == [200, 409]
    assert len(runtime_state_memory_store.snapshot(path)["pending"]) == 1


@pytest.mark.parametrize(("params", "event", "target", "error"), [
    ({"mode": "message"}, "WorkPersisted", "node", "provide message"),
    ({"mode": "message", "include_persisted": True}, "OnInput", "node", "only be attached"),
    ({"mode": "drafts", "message": "unexpected"}, "WorkPersisted", "node", "draft mode does not accept"),
    ({"mode": "drafts"}, "WorkPersisted", "source", "different node"),
])
def test_invalid_delivery_configuration(queue_app, params, event, target, error):
    _, app, path = queue_app
    with pytest.raises(EventConfigError) as raised:
        configure(app, path, params, target=target, trace_event=event)
    assert error in raised.value.errors[0]["message"]
