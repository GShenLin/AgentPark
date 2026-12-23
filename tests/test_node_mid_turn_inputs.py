"""Regression and isolation tests for zero-copy fast path in consume_mid_turn_user_inputs."""
from __future__ import annotations

import copy
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from src.node_storage import node_mid_turn_inputs
from src.node_storage.node_mid_turn_inputs import consume_mid_turn_user_inputs
from src.node_storage.pending_message_store import PendingMessageStoreError, pending_message_store
from src.node_storage.runtime_state_memory_store import (
    RuntimeStateContractError,
    RuntimeStateMemoryStore,
    runtime_state_memory_store,
)

SESSION_A = "a" * 32
SESSION_B = "b" * 32


@pytest.fixture
def isolated_config(tmp_path: Path):
    created: list[str] = []

    def make(name: str = "node") -> str:
        node_dir = tmp_path / name
        node_dir.mkdir(parents=True, exist_ok=True)
        path = node_dir / "config.json"
        path.write_text(json.dumps({"node_id": name, "type_id": "acp_agent_node"}), encoding="utf-8")
        created.append(str(path))
        return str(path)

    yield make
    for path in created:
        runtime_state_memory_store.clear(path)


def _user_item(
    item_id: str,
    *,
    session_id: str | None = None,
    delivery: str | None = None,
    source: str = "emit",
    depth: int = 0,
    link_id: str = "",
    access_role: str = "developer",
    role: str = "user",
) -> dict:
    item: dict = {
        "source": source,
        "depth": depth,
        "from": "node",
        "_access_role": access_role,
        "queue_id": item_id,
        "queue_revision": 1,
        "payload": {"id": item_id, "role": role, "parts": [{"type": "text", "text": f"msg-{item_id}"}]},
    }
    if session_id is not None:
        item["session_id"] = session_id
    if delivery is not None:
        item["delivery"] = delivery
    if link_id:
        item["link_id"] = link_id
    return item


def _synthetic_large_state(
    *,
    pending: list[dict] | None = None,
    inflight_session_ids: tuple[str, ...] = (SESSION_A,),
    extra: dict | None = None,
) -> dict:
    inflight_turns = {
        sid: {
            "trace_id": f"inflight-{sid}",
            "session_id": sid,
            "payload": {"role": "user", "parts": [{"type": "text", "text": f"inflight-{sid}-" + ("I" * 50_000)}]},
        }
        for sid in inflight_session_ids
    }
    state: dict = {
        "state": "working",
        "inflight": next(iter(inflight_turns.values())),
        "inflight_sessions": inflight_turns,
        "node_event_seq": 10,
        "last_message": "L" * 100_000,
        "runtime_events": [{"type": "tool_call_end", "index": i, "preview": "E" * 1_000} for i in range(120)],
        "runtime_tool_calls": [{"call_id": f"call-{i}", "name": "read_file", "arguments": {"blob": "T" * 1_000}} for i in range(80)],
        "provider_request_summaries": [{"request_index": i, "summary": "S" * 1_000} for i in range(40)],
        "completed_requests": [{"request_id": f"req-{i}", "output": "C" * 2_000} for i in range(40)],
        "last_completed_request": {"request_id": "req-last", "output": "R" * 50_000},
        "goal_state": {"active": True, "notes": ["G" * 1_000 for _ in range(20)]},
    }
    if pending is not None:
        state["pending"] = pending
        state["pending_count"] = len(pending)
    if extra:
        state.update(extra)
    return state


def _read_session_messages(config_path: str, session_id: str) -> list[dict]:
    node_dir = Path(config_path).parent
    messages_path = (
        node_dir / "messages.jsonl"
        if session_id == "default"
        else node_dir / "sessions" / session_id / "messages.jsonl"
    )
    if not messages_path.exists():
        return []
    return [json.loads(line) for line in messages_path.read_text(encoding="utf-8").splitlines() if line.strip()]


_LARGE_UNRELATED_FIELDS = (
    "runtime_events",
    "runtime_tool_calls",
    "provider_request_summaries",
    "completed_requests",
    "last_completed_request",
    "inflight",
    "inflight_sessions",
    "goal_state",
)


def _forbidden_large_ids(stored: dict, *, include_pending: bool = False) -> set[int]:
    ids = {id(stored[name]) for name in _LARGE_UNRELATED_FIELDS if name in stored}
    if include_pending and "pending" in stored:
        ids.add(id(stored["pending"]))
        ids.update(id(item["payload"]["parts"]) for item in stored["pending"])
    return ids


@pytest.mark.parametrize("pending", [None, []])
def test_empty_queue_avoids_copying_unrelated_large_fields_and_disk_writes(isolated_config, monkeypatch, pending):
    config_path = isolated_config()
    runtime_state_memory_store.replace(config_path, _synthetic_large_state(pending=pending))
    version_before = runtime_state_memory_store.version(config_path)
    stored = runtime_state_memory_store._items[runtime_state_memory_store._key(config_path)]
    forbidden_ids = _forbidden_large_ids(stored)
    original_deepcopy = copy.deepcopy

    def track_deepcopy(value, *args, **kwargs):
        if id(value) in forbidden_ids or value is stored:
            raise AssertionError("empty queue poll must not copy full or unrelated runtime state")
        return original_deepcopy(value, *args, **kwargs)

    def forbid_write(*_args, **_kwargs):
        raise AssertionError("empty queue poll must not write pending_messages.json")

    monkeypatch.setattr("src.node_storage.runtime_state_memory_store.copy.deepcopy", track_deepcopy)
    monkeypatch.setattr(pending_message_store, "write", forbid_write)

    assert consume_mid_turn_user_inputs(config_path, session_id=SESSION_A) == []
    assert runtime_state_memory_store.version(config_path) == version_before
    assert runtime_state_memory_store.snapshot_fields(config_path, {"node_event_seq"})["node_event_seq"] == 10


def test_non_consumable_queue_for_session_avoids_copying_unrelated_fields_and_parts(isolated_config, monkeypatch):
    config_path = isolated_config()
    non_consumable = [
        _user_item("queued-a", session_id=SESSION_A, delivery="queue"),
        _user_item("other-session-b", session_id=SESSION_B, delivery="immediate"),
        _user_item("propagated", session_id=SESSION_A, source="propagate", depth=1),
        _user_item("linked", session_id=SESSION_A, link_id="link-1"),
        _user_item("assistant-role", session_id=SESSION_A, role="assistant"),
        _user_item("group-queued", session_id=SESSION_A, source="group_task_help", delivery="queue"),
        _user_item("group-no-delivery", session_id=SESSION_A, source="group_task_feedback"),
        _user_item("nondev-a", session_id=SESSION_A, delivery="immediate", access_role="nondeveloper"),
    ]
    runtime_state_memory_store.replace(
        config_path,
        _synthetic_large_state(pending=non_consumable, inflight_session_ids=(SESSION_A, SESSION_B)),
    )
    version_before = runtime_state_memory_store.version(config_path)
    stored = runtime_state_memory_store._items[runtime_state_memory_store._key(config_path)]
    forbidden_ids = _forbidden_large_ids(stored, include_pending=True)
    original_deepcopy = copy.deepcopy

    def track_deepcopy(value, *args, **kwargs):
        if id(value) in forbidden_ids or value is stored:
            raise AssertionError("non-consumable queue poll must not copy unrelated fields or pending payloads")
        return original_deepcopy(value, *args, **kwargs)

    def forbid_write(*_args, **_kwargs):
        raise AssertionError("non-consumable queue poll must not write pending_messages.json")

    monkeypatch.setattr("src.node_storage.runtime_state_memory_store.copy.deepcopy", track_deepcopy)
    monkeypatch.setattr(pending_message_store, "write", forbid_write)

    assert consume_mid_turn_user_inputs(config_path, session_id=SESSION_A, developer_only=True) == []
    assert runtime_state_memory_store.version(config_path) == version_before


def test_consumable_hit_copies_only_queue_fields_not_large_unrelated_or_inflight_fields(isolated_config, monkeypatch):
    config_path = isolated_config()
    initial = _synthetic_large_state(
        pending=[
            _user_item("hit-a", session_id=SESSION_A, delivery="immediate"),
            _user_item("keep-b", session_id=SESSION_B, delivery="queue"),
        ],
    )
    runtime_state_memory_store.replace(config_path, initial)

    stored = runtime_state_memory_store._items[runtime_state_memory_store._key(config_path)]
    forbidden_ids = _forbidden_large_ids(stored)
    original_deepcopy = copy.deepcopy
    copied_forbidden: list[str] = []

    def track_deepcopy(value, *args, **kwargs):
        if id(value) in forbidden_ids:
            copied_forbidden.append(type(value).__name__)
        return original_deepcopy(value, *args, **kwargs)

    monkeypatch.setattr("src.node_storage.runtime_state_memory_store.copy.deepcopy", track_deepcopy)

    consumed = consume_mid_turn_user_inputs(config_path, session_id=SESSION_A)
    assert [entry["queue_id"] for entry in consumed] == ["hit-a"]
    assert copied_forbidden == []

    # Returned items must be detached from internal store state.
    consumed[0]["payload"]["parts"].append({"type": "text", "text": "mutated-by-caller"})
    snap = runtime_state_memory_store.snapshot(config_path)
    assert [entry["queue_id"] for entry in snap["pending"]] == ["keep-b"]
    assert snap["pending_count"] == 1
    assert snap["node_event_seq"] == 11
    assert snap["last_message"] == initial["last_message"]
    assert len(snap["runtime_events"]) == len(initial["runtime_events"])
    assert [entry["queue_id"] for entry in RuntimeStateMemoryStore().snapshot(config_path)["pending"]] == ["keep-b"]
    assert [m["id"] for m in _read_session_messages(config_path, SESSION_A)] == ["hit-a"]


def test_pending_order_limit_permissions_group_sources_and_session_isolation(isolated_config):
    config_path = isolated_config()
    pending = [
        _user_item("a1", session_id=SESSION_A, delivery="immediate"),
        _user_item("b1", session_id=SESSION_B, delivery="immediate"),
        _user_item("a2-queued", session_id=SESSION_A, delivery="queue"),
        _user_item("a3-nondev", session_id=SESSION_A, delivery="immediate", access_role="nondeveloper"),
        _user_item("a4-group-help", session_id=SESSION_A, source="group_task_help", delivery="immediate"),
        _user_item("a5-group-nondev", session_id=SESSION_A, source="group_task", delivery="immediate", access_role="nondeveloper"),
        _user_item("a6-extra", session_id=SESSION_A, delivery="immediate"),
        _user_item("b2-group-fb", session_id=SESSION_B, source="group_task_feedback", delivery="immediate"),
    ]
    runtime_state_memory_store.replace(
        config_path,
        _synthetic_large_state(pending=pending, inflight_session_ids=(SESSION_A, SESSION_B)),
    )

    first_a = consume_mid_turn_user_inputs(config_path, limit=2, developer_only=True, session_id=SESSION_A)
    assert [item["queue_id"] for item in first_a] == ["a1", "a4-group-help"]
    snap = runtime_state_memory_store.snapshot(config_path)
    assert [item["queue_id"] for item in snap["pending"]] == [
        "b1", "a2-queued", "a3-nondev", "a5-group-nondev", "a6-extra", "b2-group-fb",
    ]
    assert snap["pending_count"] == 6 and snap["node_event_seq"] == 11

    second_a = consume_mid_turn_user_inputs(config_path, limit=16, developer_only=True, session_id=SESSION_A)
    assert [item["queue_id"] for item in second_a] == ["a6-extra"]

    third_a = consume_mid_turn_user_inputs(config_path, limit=16, developer_only=False, session_id=SESSION_A)
    assert [item["queue_id"] for item in third_a] == ["a3-nondev", "a5-group-nondev"]

    first_b = consume_mid_turn_user_inputs(config_path, limit=16, developer_only=True, session_id=SESSION_B)
    assert [item["queue_id"] for item in first_b] == ["b1", "b2-group-fb"]

    final_snap = runtime_state_memory_store.snapshot(config_path)
    assert [item["queue_id"] for item in final_snap["pending"]] == ["a2-queued"]
    assert final_snap["pending_count"] == 1 and final_snap["node_event_seq"] == 14
    assert [m["id"] for m in _read_session_messages(config_path, SESSION_A)] == [
        "a1", "a4-group-help", "a6-extra", "a3-nondev", "a5-group-nondev",
    ]
    assert [m["id"] for m in _read_session_messages(config_path, SESSION_B)] == ["b1", "b2-group-fb"]


@pytest.mark.parametrize(
    "overrides,target_session",
    [
        ({"_stop_requested": True}, SESSION_A),
        ({"_delete_requested": True}, SESSION_A),
        ({"state": "idle"}, SESSION_A),
        ({"state": "stop"}, SESSION_A),
        ({}, SESSION_B),
    ],
)
def test_stop_delete_idle_and_non_inflight_block_consumption_without_deepcopy(
    isolated_config, monkeypatch, overrides, target_session
):
    config_path = isolated_config()
    pending = [
        _user_item("a1", session_id=SESSION_A, delivery="immediate"),
        _user_item("b1", session_id=SESSION_B, delivery="immediate"),
    ]
    runtime_state_memory_store.replace(config_path, _synthetic_large_state(pending=pending, extra=overrides))
    version_before = runtime_state_memory_store.version(config_path)

    def forbid_deepcopy(*_args, **_kwargs):
        raise AssertionError("blocked consumption must not call copy.deepcopy")

    monkeypatch.setattr("src.node_storage.runtime_state_memory_store.copy.deepcopy", forbid_deepcopy)

    assert consume_mid_turn_user_inputs(config_path, session_id=target_session) == []
    assert runtime_state_memory_store.version(config_path) == version_before
    monkeypatch.undo()
    assert len(runtime_state_memory_store.snapshot(config_path)["pending"]) == 2


def test_retry_after_persist_delivered_message_failure_is_atomic_and_idempotent(isolated_config, monkeypatch):
    config_path = isolated_config()
    items = [
        _user_item("retry-1", session_id=SESSION_A, delivery="immediate"),
        _user_item("retry-2", session_id=SESSION_A, delivery="immediate"),
    ]
    runtime_state_memory_store.replace(config_path, _synthetic_large_state(pending=items))
    real_persist = node_mid_turn_inputs.persist_delivered_message
    fail_once = {"triggered": False}

    def flaky_persist(path: str, item: dict) -> bool:
        if item.get("queue_id") == "retry-2" and not fail_once["triggered"]:
            fail_once["triggered"] = True
            raise OSError("transient history write failure")
        return real_persist(path, item)

    monkeypatch.setattr(node_mid_turn_inputs, "persist_delivered_message", flaky_persist)

    with pytest.raises(OSError, match="transient history write failure"):
        consume_mid_turn_user_inputs(config_path, session_id=SESSION_A)

    snap_after_fail = runtime_state_memory_store.snapshot(config_path)
    assert [item["queue_id"] for item in snap_after_fail["pending"]] == ["retry-1", "retry-2"]
    assert snap_after_fail["node_event_seq"] == 10

    consumed = consume_mid_turn_user_inputs(config_path, session_id=SESSION_A)
    assert [item["queue_id"] for item in consumed] == ["retry-1", "retry-2"]
    snap_after_retry = runtime_state_memory_store.snapshot(config_path)
    assert snap_after_retry["pending"] == [] and snap_after_retry["pending_count"] == 0
    assert snap_after_retry["node_event_seq"] == 11
    assert [m["id"] for m in _read_session_messages(config_path, SESSION_A)] == ["retry-1", "retry-2"]


def test_retry_after_pending_store_write_failure_preserves_queue_and_deduplicates_history(isolated_config, monkeypatch):
    import src.file_transaction as transaction

    config_path = isolated_config()
    runtime_state_memory_store.replace(
        config_path,
        _synthetic_large_state(pending=[_user_item("disk-1", session_id=SESSION_A, delivery="immediate")]),
    )
    real_fsync = transaction.os.fsync

    def fail_fsync(_fd):
        raise OSError("simulated disk full")

    monkeypatch.setattr(transaction.os, "fsync", fail_fsync)
    with pytest.raises(PendingMessageStoreError, match="simulated disk full"):
        consume_mid_turn_user_inputs(config_path, session_id=SESSION_A)

    snap_after_fail = runtime_state_memory_store.snapshot(config_path)
    assert [item["queue_id"] for item in snap_after_fail["pending"]] == ["disk-1"]
    assert snap_after_fail["node_event_seq"] == 10
    assert [item["queue_id"] for item in RuntimeStateMemoryStore().snapshot(config_path)["pending"]] == ["disk-1"]

    monkeypatch.setattr(transaction.os, "fsync", real_fsync)
    consumed = consume_mid_turn_user_inputs(config_path, session_id=SESSION_A)
    assert [item["queue_id"] for item in consumed] == ["disk-1"]
    reloaded = RuntimeStateMemoryStore().snapshot(config_path)
    assert reloaded.get("pending", []) == [] and reloaded["pending_count"] == 0
    assert [m["id"] for m in _read_session_messages(config_path, SESSION_A)] == ["disk-1"]


def test_concurrent_enqueue_consume_and_unrelated_updates_lose_no_messages(isolated_config):
    config_path = isolated_config()
    runtime_state_memory_store.replace(
        config_path,
        _synthetic_large_state(
            pending=[_user_item("stay-queued", session_id=SESSION_A, delivery="queue")],
            inflight_session_ids=(SESSION_A, SESSION_B),
        ),
    )
    per_session = 30
    done_producing = False
    consumed_a: list[str] = []
    consumed_b: list[str] = []

    def producer(session_id: str, prefix: str) -> None:
        for index in range(per_session):
            item = _user_item(f"{prefix}-{index}", session_id=session_id, delivery="immediate")
            runtime_state_memory_store.update(
                config_path,
                lambda payload, entry=item: payload.setdefault("pending", []).append(entry),
            )

    def consumer(session_id: str, bucket: list[str]) -> None:
        while True:
            items = consume_mid_turn_user_inputs(config_path, limit=4, session_id=session_id)
            bucket.extend(item["queue_id"] for item in items)
            if done_producing and not items:
                tail = consume_mid_turn_user_inputs(config_path, limit=16, session_id=session_id)
                bucket.extend(item["queue_id"] for item in tail)
                if not tail:
                    break

    def unrelated_writer() -> None:
        for index in range(per_session):
            runtime_state_memory_store.update_fields(
                config_path,
                {"last_message"},
                lambda payload, idx=index: payload.update(last_message=f"stream-{idx}"),
            )

    with ThreadPoolExecutor(max_workers=5) as pool:
        f_prod_a = pool.submit(producer, SESSION_A, "a")
        f_prod_b = pool.submit(producer, SESSION_B, "b")
        f_cons_a = pool.submit(consumer, SESSION_A, consumed_a)
        f_cons_b = pool.submit(consumer, SESSION_B, consumed_b)
        f_writer = pool.submit(unrelated_writer)
        f_prod_a.result(timeout=15)
        f_prod_b.result(timeout=15)
        f_writer.result(timeout=15)
        done_producing = True
        f_cons_a.result(timeout=15)
        f_cons_b.result(timeout=15)

    assert consumed_a == [f"a-{i}" for i in range(per_session)]
    assert consumed_b == [f"b-{i}" for i in range(per_session)]
    snap = runtime_state_memory_store.snapshot(config_path)
    assert [item["queue_id"] for item in snap["pending"]] == ["stay-queued"]
    assert snap["pending_count"] == 1 and snap["last_message"] == f"stream-{per_session - 1}"
    assert [item["queue_id"] for item in RuntimeStateMemoryStore().snapshot(config_path)["pending"]] == ["stay-queued"]
    assert [m["id"] for m in _read_session_messages(config_path, SESSION_A)] == [f"a-{i}" for i in range(per_session)]
    assert [m["id"] for m in _read_session_messages(config_path, SESSION_B)] == [f"b-{i}" for i in range(per_session)]


def test_corrupt_runtime_projection_and_disk_queue_are_not_swallowed(isolated_config):
    mem_config = isolated_config("corrupt_mem")
    runtime_state_memory_store._items[runtime_state_memory_store._key(mem_config)] = {
        "state": "working",
        "inflight": {"session_id": SESSION_A},
        "pending": "not-a-list",
    }
    with pytest.raises(RuntimeStateContractError, match="pending must be a list"):
        consume_mid_turn_user_inputs(mem_config, session_id=SESSION_A)

    disk_config = isolated_config("corrupt_disk")
    pending_message_store.path(disk_config).write_text("{broken-json", encoding="utf-8")
    with pytest.raises(PendingMessageStoreError):
        consume_mid_turn_user_inputs(disk_config, session_id=SESSION_A)
