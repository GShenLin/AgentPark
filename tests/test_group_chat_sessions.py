"""A group chat runs real queued turns with separate per-agent session history."""
import json
from pathlib import Path
from threading import Event

from src.agent_groups.contracts import CreateGroup
from src.agent_groups.membership import GroupMembership
from src.agent_groups.repository import GroupRepository
from src.message_protocol import build_text_envelope, envelope_text
from src.web_backend import graph_node_execution
from src.node_storage import runtime_paths
from src.web_backend.graph_runner_runtime import _GraphRunnerWakeSignal
from src.web_backend.graph_runner_state import GraphExecutor, GraphRunnerState
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from tests.test_node_message_queue import queue_app


def test_group_chat_dispatches_to_each_participant_and_reuses_only_its_own_sessions(queue_app, monkeypatch):
    client, app, path = queue_app
    core = app.state.test_core
    directory = Path(path).parent.parent
    second = directory / "second" / "config.json"
    second.parent.mkdir()
    second.write_text(json.dumps({"node_id": "second", "graph_id": "work", "name": "second",
                                  "type_id": "codex_node"}), encoding="utf-8")
    runtime_state_memory_store.replace(path, {"state": "idle"})
    runtime_state_memory_store.replace(str(second), {"state": "idle"})
    repo = GroupRepository(directory)
    board = GroupMembership(repo).create(CreateGroup(name="Existing board group", members=[{"node_id": "node"}],
        bounds={"x": 0, "y": 0, "width": 100, "height": 100}))
    graph_url = "/api/graphs/work"
    members = [{"node_id": "node"}, {"node_id": "second"}]
    response = client.post(f"{graph_url}/group-chats", json={"name": "Planning", "members": members})
    assert response.status_code == 200, response.text
    chat = response.json()
    assert chat["kind"] == "chat" and chat["bounds"] is None
    assert repo.member_group("node").id == board.id
    assert [row["id"] for row in client.get(f"{graph_url}/groups").json()["groups"]] == [board.id]
    assert client.get(f"{graph_url}/group-chats").json()["chats"] == [chat]
    chat_url = f"{graph_url}/groups/{chat['id']}"

    def fake_node(_nodes, _kind, message, context, *, persist_input):
        assert context["group_chat_id"] == chat["id"]
        assert context["session_id"] != "default"
        assert context["consume_group_followups"]() == []
        node_id = context["node_instance_id"]
        text = envelope_text(message)
        assert 'Second question' not in text or 'First question' not in text
        return {"message": build_text_envelope(f"Reply from {node_id}", role="assistant"), "routes": []}

    monkeypatch.setattr(graph_node_execution, "_run_node_logic_with_routes", fake_node)
    monkeypatch.setattr(runtime_paths, "_get_nodes_dir", lambda: "test-nodes")
    monkeypatch.setattr(core.graph_runtime, "_ensure_node_runtime_ports", lambda _graph, _node, _path, cfg: cfg)
    runner = GraphRunnerState(None, Event(), _GraphRunnerWakeSignal(), GraphExecutor("work"))

    for i, text in enumerate(("First question", "Second question"), 1):
        response = client.post(f"{chat_url}/messages", json={"text": text, "request_id": str(i)})
        assert response.status_code == 200, response.text
        seq = response.json()["seq"]
        core.group_delivery.poll_graph(directory)
        core.graph_runtime._run_scheduler_batch("work", runner)
        for active in list(runner.active_tasks.values()):
            active.future.result(timeout=10)

        events = client.get(f"{chat_url}/events").json()["events"]
        replies = [event for event in events if event["kind"] == "reply" and event["payload"]["request_seqs"] == [seq]]
        assert {event["actor_id"]: event["payload"]["text"] for event in replies} == {
            "node": "Reply from node", "second": "Reply from second"}

    for config in (Path(path), second):
        node_id = config.parent.name
        public_sessions = client.get(f"/api/nodes/instances/{node_id}/sessions?graph_id=work").json()["sessions"]
        assert [session["id"] for session in public_sessions] == ["default"]
        sessions = list((config.parent / "sessions").glob("*/session.json"))
        assert len(sessions) == 1 and json.loads(sessions[0].read_text(encoding="utf-8"))["group_chat_id"] == chat["id"]
        history = (sessions[0].parent / "messages.jsonl").read_text(encoding="utf-8")
        assert "First question" in history and "Second question" in history
