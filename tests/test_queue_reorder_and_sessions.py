"""Queue ordering and session transfer share the runner's atomic mutation lock."""
import copy
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.message_protocol import build_text_envelope
from src.node_storage.node_config_store import NodeConfigStore
from src.node_storage.node_session_store import create_session, list_sessions, read_session
from src.node_storage.node_session_turns import inflight_sessions
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from tests.test_node_message_queue import change, queue_app, read, submit


def move(client, item, anchor, position="before"):
    return change(client, item, "move", anchor_id=anchor["id"], anchor_revision=anchor["revision"], position=position)


def test_drag_order_is_saved_and_becomes_the_execution_order(queue_app):
    client, _, path = queue_app
    first, second, third = [submit(client, name) for name in ("first", "second", "third")]
    result = move(client, third, first)
    assert result.status_code == 200, result.text
    assert [item["id"] for item in result.json()["items"]] == [third["id"], first["id"], second["id"]]
    assert result.json()["items"][0]["revision"] == third["revision"] + 1
    runtime_state_memory_store.clear(path)
    assert [item["id"] for item in read(client)["items"]] == [third["id"], first["id"], second["id"]]
    picked = NodeConfigStore().dequeue_pending_to_working(path)
    assert picked["queue_id"] == third["id"]


def test_move_after_and_conflicts_preserve_current_queue(queue_app):
    client, _, _ = queue_app
    first, second, third = [submit(client, name) for name in ("first", "second", "third")]
    assert move(client, first, third, "after").status_code == 200
    expected = read(client)["items"]
    assert [item["id"] for item in expected] == [second["id"], third["id"], first["id"]]
    assert move(client, first, second).status_code == 409  # Old source revision.
    assert move(client, second, first).status_code == 409  # Old anchor revision.
    assert read(client)["items"] == expected


def test_sorting_does_not_move_another_sessions_slots_or_released_items(queue_app):
    client, _, path = queue_app
    first, second, third = [submit(client, name) for name in ("first", "second", "third")]
    released = submit(client, "already released")
    assert change(client, released, "send_now").status_code == 200
    other = create_session(path, "Other")
    def insert(state):
        state["pending"].insert(2, {"queue_id": "other", "queue_revision": 1, "delivery": "queue",
                                   "session_id": other["id"], "payload": build_text_envelope("other")})
    runtime_state_memory_store.update(path, insert)
    before = copy.deepcopy(runtime_state_memory_store.snapshot(path)["pending"])
    assert move(client, third, first).status_code == 200
    after = runtime_state_memory_store.snapshot(path)["pending"]
    assert after[0] == before[0]  # Released prefix is unchanged.
    assert after[2] == before[2]  # The other session keeps its slot.
    assert move(client, second, released).status_code == 409


def test_remote_sorting_cannot_use_another_users_message_as_anchor(queue_app):
    client, app, _ = queue_app
    local = submit(client, "private")
    remote = TestClient(app, client=("10.0.0.9", 12345), headers={
        "X-AgentPark-Client-Id": "queue-remote", "X-AgentPark-Username": "Remote"})
    one, two = submit(remote, "one"), submit(remote, "two")
    assert move(remote, two, one).status_code == 200
    assert move(remote, one, local).status_code == 409
    assert change(remote, one, "new_session").status_code == 403
    assert read(remote)["can_start_session"] is False


@pytest.mark.parametrize("position", ["invalid", "", None, []])
def test_bad_move_contract_does_not_change_the_queue(queue_app, position):
    client, _, _ = queue_app
    first, second = submit(client, "one"), submit(client, "two")
    assert move(client, second, first, position).status_code == 422
    assert [item["id"] for item in read(client)["items"]] == [first["id"], second["id"]]


def test_new_session_preserves_the_complete_message_and_can_run_independently(queue_app):
    client, app, path = queue_app
    message = build_text_envelope("新会话的第一条消息")
    message["parts"].extend([
        {"type": "resource", "resource": {"kind": "image", "uri": "C:/photo.png", "name": "photo.png"}},
        {"type": "meta", "meta": {"requested_skills": ["review"]}},
    ])
    # Queue admission validates skill availability separately; preserve an
    # already admitted skill selection here, as the transfer must not strip it.
    selected = submit(client, "initial")
    following = submit(client, "stay in original session")
    def update(state):
        item = state["pending"][0]
        item["payload"]["parts"] = message["parts"]
        item["uses_node_goal"] = True
    runtime_state_memory_store.update(path, update)
    original = copy.deepcopy(runtime_state_memory_store.snapshot(path)["pending"][0])
    result = change(client, selected, "new_session")
    assert result.status_code == 200, result.text
    new_id = result.json()["created_session_id"]
    assert [item["id"] for item in result.json()["items"]] == [following["id"]]
    session = read_session(path, new_id)
    assert session["title"] == "新会话的第一条消息" and session["title_source"] == "automatic"
    state = runtime_state_memory_store.snapshot(path)
    moved = state["pending"][0]
    assert moved["payload"] == original["payload"]
    assert moved["session_id"] == new_id and moved["queue_id"] == original["queue_id"]
    assert moved["queue_revision"] == original["queue_revision"] + 1
    assert "uses_node_goal" not in moved
    assert "default" in inflight_sessions(state)
    picked = NodeConfigStore().dequeue_pending_to_working(path, runtime_owner_id=app.state.test_core.runtime_owner_id,
                                                       parallel_sessions=True)
    assert picked["session_id"] == new_id
    assert not Path(path).with_name("messages.jsonl").exists()


def test_new_session_transfer_is_durable_and_cannot_be_repeated(queue_app):
    client, _, path = queue_app
    item = submit(client, "fresh session")
    result = change(client, item, "new_session")
    assert result.status_code == 200
    new_id = result.json()["created_session_id"]
    assert change(client, item, "new_session").status_code == 404
    runtime_state_memory_store.clear(path)
    assert read(client)["items"] == []
    restored = runtime_state_memory_store.snapshot(path)["pending"]
    assert len(restored) == 1 and restored[0]["session_id"] == new_id
    assert [session["id"] for session in list_sessions(path)].count(new_id) == 1


def test_transfer_racing_with_execution_never_duplicates_the_message(queue_app):
    client, _, path = queue_app
    item = submit(client, "only once")
    runtime_state_memory_store.update(path, lambda state: (state.update(state="idle"), state.pop("inflight", None)))
    with ThreadPoolExecutor(max_workers=2) as pool:
        claim = pool.submit(NodeConfigStore().dequeue_pending_to_working, path)
        transfer = pool.submit(change, client, item, "new_session")
        picked, result = claim.result(), transfer.result()
    state = runtime_state_memory_store.snapshot(path)
    assert len(state.get("pending", [])) + bool(state.get("inflight")) == 1
    assert picked["queue_id"] == item["id"]
    assert result.status_code in {200, 409}
    if result.status_code == 200:
        assert picked["session_id"] == result.json()["created_session_id"]


def test_paused_node_cannot_transfer_a_message_to_start_a_new_session(queue_app):
    client, _, path = queue_app
    item = submit(client, "wait")
    runtime_state_memory_store.update(path, lambda state: state.update(state="stop"))
    before = list_sessions(path)
    assert change(client, item, "new_session").status_code == 409
    assert list_sessions(path) == before
    assert read(client)["items"][0]["id"] == item["id"]


def test_queue_write_failure_keeps_the_source_and_retry_uses_one_new_session(queue_app, monkeypatch):
    from src.node_storage.pending_message_store import PendingMessageStoreError, pending_message_store
    client, _, path = queue_app
    item = submit(client, "retry safely")
    def fail(*_):
        raise PendingMessageStoreError("disk unavailable")
    with monkeypatch.context() as patch:
        patch.setattr(pending_message_store, "write", fail)
        with pytest.raises(PendingMessageStoreError, match="disk unavailable"):
            change(client, item, "new_session")
    assert read(client)["items"] == [item]
    before_retry = list_sessions(path)
    result = change(client, item, "new_session")
    assert result.status_code == 200
    assert len(list_sessions(path)) == len(before_retry)
    assert len(runtime_state_memory_store.snapshot(path)["pending"]) == 1
