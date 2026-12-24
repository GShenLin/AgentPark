from src.node_storage.node_session_cache import invalidate_session_cache
from src.node_storage.node_session_store import create_session, record_session_completion
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from tests.test_node_message_queue import queue_app
from tests.test_node_session_management import GRAPH, URL, archive, create


def test_group_task_read_is_scoped_to_the_displayed_completions(queue_app):
    client, app, path = queue_app
    core = app.state.test_core
    runtime_state_memory_store.replace(path, {"state": "idle"})

    def enqueue(source, key, title):
        return core.node_ops.enqueue_session_task(
            "node", {"payload": title, "source": source, "idempotency_key": key},
            graph_id="work", title=title,
        )["session_id"]

    task = enqueue("group_task", "task", "组任务：调试")
    notice = enqueue("group_notice", "notice", "组任务：复核")
    help_id = enqueue("group_task_help", "help", "组求助：定位问题")
    report = enqueue("group_task_feedback", "report", "组汇报：进度")
    ordinary = create(client, "组任务：个人笔记")
    existing = create_session(path, "组任务：已有任务", category="group")["id"]
    running = create_session(path, "组任务：继续执行")["id"]
    archived = create_session(path, "组任务：归档")["id"]
    newer = create_session(path, "组任务：新结果")["id"]
    runtime_state_memory_store.replace(path, {"state": "idle"})
    for key, title in [(task, "改名后"), (help_id, "组任务：仍是求助")]:
        client.patch(f"{URL}/{key}", params=GRAPH, json={"title": title}).raise_for_status()
    cursors = {key: record_session_completion(path, key) for key in (
        task, notice, help_id, report, ordinary, existing, running, archived, newer,
    )}

    def rows():
        result = client.get(URL, params=GRAPH).raise_for_status().json()
        return {row["id"]: row for row in result["sessions"]}

    initial = rows()
    assert {key for key, row in initial.items() if row["group_task"]} == {
        task, notice, existing, running, archived, newer,
    }
    completions = {key: initial[key]["unread_completion_id"] for key in cursors}
    archive(client, archived)
    record_session_completion(path, newer)
    runtime_state_memory_store.replace(path, {"state": "working", "inflight": {"session_id": running}})
    events = []
    core.graph_events.subscribe(events.append)

    def submit(ids):
        return client.post(URL + "/read-group-tasks", params=GRAPH, json={"completions": ids})

    assert submit({}).status_code == 422
    assert submit({task: "invalid"}).status_code == 422
    assert submit({"invalid": completions[task]}).status_code == 422
    expected = {key: cursors[key] for key in (task, notice, existing)}
    assert submit(completions).raise_for_status().json() == {"read_completion_cursors": expected}
    assert submit(completions).raise_for_status().json() == {"read_completion_cursors": {}}
    changed, = [event for event in events if event["event"] == "node_sessions_changed"]
    assert changed["read_completion_cursors"] == expected
    assert changed["node_runtime"]["has_unread_session"] is True
    invalidate_session_cache(path)
    after = rows()
    assert after.keys() == initial.keys()
    for key in expected:
        assert after[key]["unread_completion_id"] is None
        assert after[key]["read_completion_cursor"] == cursors[key]
    for key in (ordinary, help_id, report, archived, running):
        assert after[key]["unread_completion_id"] == completions[key]
    assert after[newer]["unread_completion_id"] not in (None, completions[newer])


def test_last_group_task_read_clears_node_indicator(queue_app):
    client, app, path = queue_app
    session_id = create_session(path, "组任务：最后一个")["id"]
    record_session_completion(path, session_id)
    result = client.get(URL, params=GRAPH).raise_for_status().json()
    row = next(item for item in result["sessions"] if item["id"] == session_id)
    events = []
    app.state.test_core.graph_events.subscribe(events.append)
    client.post(URL + "/read-group-tasks", params=GRAPH, json={
        "completions": {session_id: row["unread_completion_id"]},
    }).raise_for_status()
    assert events[-1]["node_runtime"]["has_unread_session"] is False
