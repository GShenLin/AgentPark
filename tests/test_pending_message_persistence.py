"""Waiting-message durability without starting a provider or modifying real nodes."""
import copy
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from src.node_storage.pending_message_store import PendingMessageStoreError, pending_message_store
from src.node_storage.runtime_state_memory_store import RuntimeStateMemoryStore


def message(identifier="first", session="session-a"):
    return {
        "queue_id": identifier, "queue_revision": 3, "delivery": "queue", "session_id": session,
        "trace_id": identifier, "idempotency_key": identifier, "source": "emit",
        "_runtime_owner_id": "old-process", "_access_role": "developer", "_access_client_id": "client",
        "payload": {"id": identifier, "role": "user", "parts": [
            {"type": "text", "text": "尚未发送的中文内容"},
            {"type": "resource", "resource": {"kind": "image", "uri": "C:/attachments/photo.png"}},
            {"type": "resource", "resource": {"kind": "skill", "uri": "skill:example"}},
        ]},
    }


def test_forced_process_exit_keeps_waiting_messages_and_all_message_metadata(tmp_path):
    path = str(tmp_path / "node" / "config.json")
    pending = [message(), message("second", "session-b")]
    # os._exit skips all shutdown hooks and buffered Python cleanup.
    script = """
import json, os, sys
from src.node_storage.runtime_state_memory_store import RuntimeStateMemoryStore
store = RuntimeStateMemoryStore()
store.replace(sys.argv[1], {"state": "working", "inflight": {"trace_id": "active"},
                          "pending": json.loads(sys.argv[2])})
os._exit(17)
"""
    child = subprocess.run([sys.executable, "-c", script, path, json.dumps(pending)],
                           cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30)
    assert child.returncode == 17, child.stderr.decode(errors="replace")
    restored = RuntimeStateMemoryStore().snapshot(path)
    expected = copy.deepcopy(pending)
    for item in expected:
        item.pop("_runtime_owner_id")
    assert restored["pending"] == expected
    assert restored["pending_count"] == 2
    assert restored["state"] == "idle"
    assert "inflight" not in restored


def test_queue_changes_are_durable_but_live_projection_updates_do_not_write(tmp_path, monkeypatch):
    path = str(tmp_path / "config.json")
    store = RuntimeStateMemoryStore()
    store.replace(path, {"pending": [message(), message("deleted")]})
    writes = []
    write = pending_message_store.write
    def record(config_path, pending):
        writes.append(copy.deepcopy(pending))
        write(config_path, pending)
    monkeypatch.setattr(pending_message_store, "write", record)
    def edit(state):
        state["pending"][0]["queue_revision"] += 1
        state["pending"][0]["payload"]["parts"][0]["text"] = "编辑后保留"
        state["pending"].pop()
    store.update(path, edit)
    for _ in range(3):
        store.update(path, lambda state: state.update(state="working", last_message="streaming"))
        store.update_fields(path, {"last_message"}, lambda state: state.update(last_message="new text"))
    assert len(writes) == 1
    restored = RuntimeStateMemoryStore().snapshot(path)["pending"]
    assert [item["queue_id"] for item in restored] == ["first"]
    assert restored[0]["queue_revision"] == 4
    assert restored[0]["payload"]["parts"][0]["text"] == "编辑后保留"


def test_disk_failure_does_not_acknowledge_or_publish_a_queue_change(tmp_path, monkeypatch):
    import src.file_transaction as transaction
    path = str(tmp_path / "config.json")
    store = RuntimeStateMemoryStore()
    store.replace(path, {"pending": [message()]})
    def fail(_fd):
        raise OSError("disk unavailable")
    monkeypatch.setattr(transaction.os, "fsync", fail)
    with pytest.raises(PendingMessageStoreError, match="disk unavailable"):
        store.update(path, lambda state: state["pending"].append(message("uncommitted")))
    assert [item["queue_id"] for item in store.snapshot(path)["pending"]] == ["first"]
    assert [item["queue_id"] for item in RuntimeStateMemoryStore().snapshot(path)["pending"]] == ["first"]
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("content", ['{broken', '{"schema_version":2,"pending":[]}',
                                        '{"schema_version":1,"pending":["invalid"]}'])
def test_corrupt_queue_is_reported_and_not_silently_replaced(tmp_path, content):
    path = str(tmp_path / "config.json")
    pending_message_store.path(path).write_text(content, encoding="utf-8")
    with pytest.raises(PendingMessageStoreError):
        RuntimeStateMemoryStore().update(path, lambda state: state.update(pending=[message()]))
    assert pending_message_store.path(path).read_text(encoding="utf-8") == content


def test_concurrent_admissions_and_session_order_survive_a_new_store(tmp_path):
    path = str(tmp_path / "config.json")
    store = RuntimeStateMemoryStore()
    def enqueue(index):
        store.update(path, lambda state: state.setdefault("pending", []).append(message(str(index))))
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(enqueue, range(24)))
    before = store.snapshot(path)
    after = RuntimeStateMemoryStore().snapshot(path)
    assert len({item["queue_id"] for item in after["pending"]}) == 24
    assert [item["queue_id"] for item in after["pending"]] == [item["queue_id"] for item in before["pending"]]
    assert after["pending_count"] == 24


def test_removing_a_message_is_durable_and_nodes_remain_isolated(tmp_path):
    first, second = [str(tmp_path / node / "config.json") for node in ("one", "two")]
    store = RuntimeStateMemoryStore()
    store.replace(first, {"pending": [message("one")]})
    store.replace(second, {"pending": [message("two")]})
    store.update(first, lambda state: state.update(pending=[]))
    restarted = RuntimeStateMemoryStore()
    assert restarted.snapshot(first)["pending_count"] == 0
    assert [item["queue_id"] for item in restarted.snapshot(second)["pending"]] == ["two"]
    with pytest.raises(ValueError, match="排队任务"):
        restarted.while_quiescent([second], lambda: None)


def test_pending_file_moves_with_the_node_directory(tmp_path):
    old = tmp_path / "old" / "config.json"
    new = tmp_path / "new" / "config.json"
    store = RuntimeStateMemoryStore()
    store.replace(str(old), {"pending": [message()]})
    os.rename(old.parent, new.parent)
    store.rename(str(old), str(new))
    assert RuntimeStateMemoryStore().snapshot(str(new))["pending_count"] == 1
    assert RuntimeStateMemoryStore().snapshot(str(old))["pending_count"] == 0
