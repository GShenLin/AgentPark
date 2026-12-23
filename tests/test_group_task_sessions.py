"""Exercise Group task dispatch through the real queue and graph scheduler."""
from pathlib import Path
from threading import Event

import pytest

from src.agent_groups.contracts import CreateGroup, CreateTask, UpdateTask
from src.agent_groups.delivery import GroupDelivery
from src.agent_groups.membership import GroupMembership
from src.agent_groups.repository import GroupRepository
from src.agent_groups.tasks import GroupTasks
from src.message_protocol import build_text_envelope, envelope_text
from src.web_backend import graph_node_execution
from src.node_storage import runtime_paths
from src.web_backend.graph_runner_runtime import _GraphRunnerWakeSignal
from src.web_backend.graph_runner_state import GraphExecutor, GraphRunnerState
from src.web_backend.group_delivery import GroupDeliveryService
from src.node_storage.node_config_service import node_config_service
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from tests.test_node_message_queue import queue_app


@pytest.fixture
def task_board(queue_app):
    _, _, path = queue_app
    directory = Path(path).parent.parent
    repo = GroupRepository(directory)
    group = GroupMembership(repo).create(CreateGroup(name="Team", members=[{"node_id": "node"}],
        bounds={"x": 0, "y": 0, "width": 100, "height": 100}))
    runtime_state_memory_store.replace(path, {"state": "idle"})
    return repo, group, GroupTasks(repo), directory


@pytest.mark.parametrize("node_type", ["agent_node", "codex_node"])
def test_unlocked_tasks_share_an_owner_but_run_in_fresh_parallel_sessions(task_board, queue_app, monkeypatch, node_type):
    client, app, path = queue_app
    core = app.state.test_core
    node_config_service.patch_persistent_fields(path, {"type_id": node_type})
    repo, group, tasks, directory = task_board
    prerequisite = tasks.create(group.id, CreateTask(title="Prerequisite", owner_id="node"), "node")
    downstream = [tasks.create(group.id, CreateTask(title=f"Branch {label}", owner_id="node",
        dependencies=[prerequisite.id]), None) for label in ("A", "B")]
    core.group_delivery.poll_graph(directory)
    url = "/api/nodes/instances/node/sessions?graph_id=work"

    def rows():
        response = client.get(url)
        assert response.status_code == 200, response.text
        return {row["title"]: row for row in response.json()["sessions"]}

    assert len(rows()) == 1
    assert client.post("/api/graphs/work/emit", json={"from_id": "node", "payload": "Default chat"}).status_code == 200

    titles = {task.title for task in downstream}
    started = {title: Event() for title in [*titles, "Default chat"]}
    release = Event()

    def fake_node(_nodes, _kind, message, context, *, persist_input):
        text = envelope_text(message)
        title = next((title for title in titles if title in text), "Default chat")
        if title in titles:
            assert all(other not in text for other in titles - {title})
            assert context["session_id"] != "default"
            assert not context["uses_node_goal"]
            assert context["consume_group_followups"]() == []
        else:
            assert context["session_id"] == "default"
        started[title].set()
        assert release.wait(10)
        return {"message": build_text_envelope(f"Reply: {title}", role="assistant"), "routes": []}

    monkeypatch.setattr(graph_node_execution, "_run_node_logic_with_routes", fake_node)
    monkeypatch.setattr(runtime_paths, "_get_nodes_dir", lambda: "test-nodes")
    monkeypatch.setattr(core.graph_runtime, "_ensure_node_runtime_ports", lambda _graph, _node, _path, cfg: cfg)
    runner = GraphRunnerState(None, Event(), _GraphRunnerWakeSignal(), GraphExecutor("work"))

    try:
        core.graph_runtime._run_scheduler_batch("work", runner)
        assert started["Default chat"].wait(3)
        tasks.update(group.id, prerequisite.id, UpdateTask(expected_revision=1, status="done", evidence="Passed"), None)
        core.group_delivery.poll_graph(directory)
        queued = rows()
        assert len(queued) == 3
        GroupDeliveryService(core).poll_graph(directory)
        assert rows() == queued
        core.graph_runtime._run_scheduler_batch("work", runner)
        assert all(started[title].wait(3) for title in titles)
        assert sum(row["processing"] for row in rows().values()) == 3
    finally:
        release.set()
        for active in runner.active_tasks.values():
            active.future.result(timeout=10)

    assert all(row["unread_completion_id"] for row in rows().values())
    replies = [event["payload"] for event in repo.events(group.id)["events"] if event["kind"] == "reply"]
    assert {reply["text"]: reply["task_ids"] for reply in replies} == {
        f"Reply: {task.title}": [task.id] for task in downstream}
    assert not repo.pending_deliveries()
    for task in downstream:
        row = queued[f"组任务：{task.title}"]
        assert row["category"] == "group"
        session_id = row["id"]
        history = (Path(path).parent / "sessions" / session_id / "messages.jsonl").read_text(encoding="utf-8")
        assert f"Reply: {task.title}" in history and "Default chat" not in history
    assert queued["Default chat"]["category"] == "default"


def test_edit_before_start_supersedes_previous_delivery(task_board):
    repo, group, tasks, _ = task_board
    delivery = GroupDelivery(repo)
    task = tasks.create(group.id, CreateTask(title="Old requirement", owner_id="node"), None)
    first = delivery.batches()[0]["reference"]
    tasks.update(group.id, task.id, UpdateTask(expected_revision=1, title="New requirement"), None)
    assert [batch["reference"] for batch in delivery.batches()] == [first]
    assert delivery.resolve("node", first) == []
    assert [batch["task_title"] for batch in delivery.batches()] == ["New requirement"]


def test_restart_readmits_the_same_task_session(task_board, queue_app):
    _, app, path = queue_app
    _, group, tasks, directory = task_board
    core = app.state.test_core
    tasks.create(group.id, CreateTask(title="Recover this", owner_id="node"), None)
    core.group_delivery.poll_graph(directory)
    session = core.node_ops.list_node_sessions("node", "work")["sessions"][1]
    runtime_state_memory_store.replace(path, {"state": "idle"})
    GroupDeliveryService(core).poll_graph(directory)
    assert core.node_ops.list_node_sessions("node", "work")["sessions"][1:] == [session]
    assert runtime_state_memory_store.snapshot(path)["pending"][0]["session_id"] == session["id"]


def test_new_revision_waits_until_its_own_previous_turn_is_terminal(task_board):
    repo, group, tasks, _ = task_board
    delivery = GroupDelivery(repo)
    task = tasks.create(group.id, CreateTask(title="First revision", owner_id="node"), None)
    reference = delivery.batches()[0]["reference"]
    active = delivery.resolve("node", reference)
    delivery.mark_started("node", active)
    tasks.update(group.id, task.id, UpdateTask(expected_revision=1, title="Second revision"), None)
    assert [batch["reference"] for batch in delivery.batches()] == [reference]
    delivery.complete("node", active, reply="First result")
    second = delivery.batches()[0]["reference"]
    assert second != reference
    assert delivery.resolve("node", second)[0]["payload"]["task"]["title"] == "Second revision"


def test_upgrade_splits_pending_legacy_dependency_wakeup(task_board):
    repo, group, tasks, directory = task_board
    parent = tasks.create(group.id, CreateTask(title="Old prerequisite", owner_id="node"), "node")
    children = [tasks.create(group.id, CreateTask(title=title, owner_id="node", dependencies=[parent.id]), None)
                for title in ("Old branch 1", "Old branch 2")]
    parent = tasks.update(group.id, parent.id, UpdateTask(expected_revision=1, status="done", evidence="Passed"), "node")
    with repo.transaction() as db:
        db.execute("DELETE FROM deliveries WHERE event_seq IN (SELECT seq FROM events WHERE kind='task_ready')")
        db.execute("DELETE FROM events WHERE kind='task_ready'")
        old = repo.event(db, repo.read(db, group.id), "task_updated", "node", {
            "task": parent.model_dump(), "action_tasks": {"node": [task.id for task in children]},
        }, recipients=["node"], notify_actor=True)
        db.execute("PRAGMA user_version=5")
    delivery = GroupDelivery(GroupRepository(directory))
    batches = delivery.batches()
    assert {batch["task_title"] for batch in batches} == {task.title for task in children}
    assert next(row for row in delivery.status(group.id) if row["event_seq"] == old["seq"])["state"] == "cancelled"
    assert GroupDelivery(GroupRepository(directory)).batches() == batches
