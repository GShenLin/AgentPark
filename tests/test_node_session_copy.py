import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nodes.agent_history import load_agent_history_messages
from nodes.codex_node.runtime.app_server_client import CodexAppServerClient
from nodes.codex_node.runtime.thread_state import THREAD_STATE_FILENAME, read_selected_thread_id, write_selected_thread_id
from src.conversation_context.checkpoint import encode, save_checkpoint
from src.conversation_context.settings import ConversationSettings
from src.conversation_context.window import CHECKPOINT_PREFIX
from src.node_storage.node_memory_store import load_recent_node_memory_records
from src.node_storage.node_session_store import list_sessions, read_session, session_directory, write_session
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from tests.test_node_knowledge_deposit import append_turn
from tests.test_node_message_queue import queue_app
from tests.test_node_session_management import GRAPH, URL, archive, create


def copy(client, source):
    return client.post(f"{URL}/{source}/copy", params=GRAPH)


def history(client, session):
    return client.get(f"{URL}/{session}/history", params=GRAPH).raise_for_status().json()["messages"]


@pytest.mark.parametrize("default", [False, True])
def test_copy_preserves_continuation_and_archived_history_but_not_runtime_state(queue_app, default):
    client, _, path = queue_app
    runtime_state_memory_store.replace(path, {"state": "idle"})
    source = "default" if default else create(client, "Release plan")
    source_dir = session_directory(path, source)
    other = create(client, "Other session")
    archive_dir = source_dir / "archive" / "2026-10-28"
    archive_dir.mkdir(parents=True)
    append_turn(archive_dir, 1)
    append_turn(source_dir, 2)
    records = load_recent_node_memory_records(str(source_dir / "memory.md"), str(source_dir / "messages.jsonl"), limit=None)
    prefix = [{"id": item["id"], "record": encode({key: item.get(key) for key in ("role", "parts", "trace_id")})}
              for item in records[:2]]
    save_checkpoint(source_dir, prefix, "Archived discussion summary")
    (source_dir / "composer-draft.json").write_text("must not be copied", encoding="utf-8")
    (source_dir / "unrelated-state.json").write_text("must not be copied", encoding="utf-8")
    write_session(path, {**read_session(path, source), "completion_id": "a" * 32})
    archive(client, source)
    runtime_state_memory_store.replace(path, {"state": "working", "inflight": {"session_id": other}})
    before = history(client, source)

    result = copy(client, source).raise_for_status().json()
    assert result["title"] == ("cats original user 1" if default else "Release plan") + "（副本）"
    assert not result["archived"] and not result["processing"] and result["unread_completion_id"] is None
    destination = result["id"]
    assert destination not in {source, other}
    assert history(client, destination) == before
    assert client.get(f"{URL}/{destination}/draft", params=GRAPH).raise_for_status().json()["revision"] is None
    directory = session_directory(path, destination)
    assert not (directory / "unrelated-state.json").exists()
    assert not (directory / "config.json").exists()
    assert not (directory / "sessions").exists()
    assert (directory / "archive" / archive_dir.name / "memory.md").is_file()
    assert read_session(path, source)["completion_id"] == "a" * 32

    context = load_agent_history_messages(
        memory_path=str(directory / "memory.md"), messages_path=str(directory / "messages.jsonl"),
        current_message=None, provider_id="test", public_base_url=None, settings=ConversationSettings(),
    )
    assert [(item["role"], item["content"]) for item in context] == [
        ("assistant", CHECKPOINT_PREFIX + "Archived discussion summary"),
        ("user", "cats original user 2"), ("assistant", "cats original assistant 2"),
    ]
    append_turn(directory, 3)
    assert len(history(client, destination)) == 6
    assert history(client, source) == before


def test_copy_checks_access_and_running_source_but_never_duplicates_pending_items(queue_app):
    client, app, path = queue_app
    remote = TestClient(app, client=("192.0.2.1", 12345))
    assert copy(remote, "default").status_code == 403
    assert copy(client, "default").status_code == 409
    assert copy(client, "not-a-session").status_code == 404
    assert [row["id"] for row in list_sessions(path)] == ["default"]
    pending = [{"session_id": "default", "payload": {"role": "user", "parts": []}}]
    runtime_state_memory_store.replace(path, {"state": "stop", "pending": pending})
    result = copy(client, "default").raise_for_status().json()
    assert history(client, result["id"]) == []
    assert runtime_state_memory_store.snapshot(path)["pending"] == pending


def test_codex_fork_uses_a_new_native_thread_and_failure_does_not_publish_session(queue_app, monkeypatch):
    client, _, path = queue_app
    runtime_state_memory_store.replace(path, {"state": "idle"})
    config = Path(path)
    config.write_text(json.dumps({**json.loads(config.read_text(encoding="utf-8")), "type_id": "codex_node"}), encoding="utf-8")
    source = create(client, "Native thread")
    source_dir = session_directory(path, source)
    append_turn(source_dir, 1)
    source_state = str(source_dir / THREAD_STATE_FILENAME)
    write_selected_thread_id(source_state, "source-thread")
    calls = []
    thread_id = "forked-thread"

    class Client(CodexAppServerClient):
        def __init__(self, command):
            calls.append(command)

        def request(self, method, params, **kwargs):
            calls.append((method, params))
            return {"thread": {"id": thread_id}}

        def close(self):
            calls.append("closed")

    monkeypatch.setattr("nodes.codex_node.runtime.app_server_client.CodexAppServerClient", Client)
    monkeypatch.setattr("src.harness.install_manager.resolve_command", lambda *_: "test-codex")
    fork = copy(client, source).raise_for_status().json()["id"]
    assert calls[0] == "test-codex" and calls[2] == "closed"
    method, params = calls[1]
    assert method == "thread/fork" and params["threadId"] == "source-thread" and params["ephemeral"] is False
    assert read_selected_thread_id(str(session_directory(path, fork) / THREAD_STATE_FILENAME)) == "forked-thread"
    assert read_selected_thread_id(source_state) == "source-thread"
    assert history(client, fork) == history(client, source)

    thread_id = "source-thread"
    before = set((source_dir.parent).iterdir())
    failure = copy(client, source)
    assert failure.status_code == 500 and "new forked thread id" in failure.json()["detail"]
    assert set(source_dir.parent.iterdir()) == before
    assert calls[-1] == "closed"

    empty = create(client, "Prepared without a turn")
    write_selected_thread_id(str(session_directory(path, empty) / THREAD_STATE_FILENAME), "unused-thread")
    calls.clear()
    empty_copy = copy(client, empty).raise_for_status().json()["id"]
    assert not calls
    assert not (session_directory(path, empty_copy) / THREAD_STATE_FILENAME).exists()
