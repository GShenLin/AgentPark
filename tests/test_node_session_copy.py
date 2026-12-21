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


def copy(client, source, *, up_to_message_id: str | None = None):
    if up_to_message_id is None:
        return client.post(f"{URL}/{source}/copy", params=GRAPH)
    return client.post(f"{URL}/{source}/copy", params=GRAPH, json={"up_to_message_id": up_to_message_id})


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


def test_branch_truncates_history_preserves_metadata_and_handles_checkpoints_and_archives(queue_app):
    from src.conversation_context.checkpoint import FILENAME as CHECKPOINT_FILENAME
    from src.node_storage.node_memory_store import append_node_memory_entry

    client, _, path = queue_app
    runtime_state_memory_store.replace(path, {"state": "idle"})
    source = create(client, "Design thread")
    source_dir = session_directory(path, source)
    archive_dir = source_dir / "archive" / "2026-10-28"
    archive_dir.mkdir(parents=True)
    append_turn(archive_dir, 1)
    append_turn(source_dir, 2)
    append_node_memory_entry(
        str(source_dir / "memory.md"),
        str(source_dir / "messages.jsonl"),
        "metadata",
        {
            "id": "meta-2",
            "role": "metadata",
            "parts": [{
                "type": "structured",
                "data": {
                    "kind": "response_metadata",
                    "scope": "final_assistant",
                    "target": {"type": "message", "message_id": "assistant-2"},
                    "response_metadata": {"model": "test"},
                },
            }],
        },
    )
    append_turn(source_dir, 3)

    records = load_recent_node_memory_records(str(source_dir / "memory.md"), str(source_dir / "messages.jsonl"), limit=None)
    dialogue = [item for item in records if item["role"] in {"user", "assistant"}]
    prefix = [{"id": item["id"], "record": encode({key: item.get(key) for key in ("role", "parts", "trace_id")})}
              for item in dialogue[:2]]
    save_checkpoint(source_dir, prefix, "Turn 1 summary")
    before_source = history(client, source)

    # Branch at assistant-2 (keeps turn 1 archive, turn 2 + meta-2, and valid checkpoint; drops turn 3).
    branched = copy(client, source, up_to_message_id="assistant-2").raise_for_status().json()
    assert branched["title"] == "Design thread（分支）"
    branch_dir = session_directory(path, branched["id"])
    branch_records = load_recent_node_memory_records(
        str(branch_dir / "memory.md"), str(branch_dir / "messages.jsonl"), limit=None,
    )
    assert [item["id"] for item in branch_records] == ["user-1", "assistant-1", "user-2", "assistant-2", "meta-2"]
    assert (branch_dir / CHECKPOINT_FILENAME).is_file()
    context = load_agent_history_messages(
        memory_path=str(branch_dir / "memory.md"), messages_path=str(branch_dir / "messages.jsonl"),
        current_message=None, provider_id="test", public_base_url=None, settings=ConversationSettings(),
    )
    assert [(item["role"], item["content"]) for item in context] == [
        ("assistant", CHECKPOINT_PREFIX + "Turn 1 summary"),
        ("user", "cats original user 2"),
        ("assistant", "cats original assistant 2"),
    ]

    # Branch at user-1 inside the archive dir (drops assistant-1, active messages, and stale checkpoint).
    early = copy(client, source, up_to_message_id="user-1").raise_for_status().json()
    early_dir = session_directory(path, early["id"])
    early_records = load_recent_node_memory_records(
        str(early_dir / "memory.md"), str(early_dir / "messages.jsonl"), limit=None,
    )
    assert [item["id"] for item in early_records] == ["user-1"]
    assert not (early_dir / "messages.jsonl").exists()
    assert not (early_dir / CHECKPOINT_FILENAME).exists()
    assert "cats original user 1" in (early_dir / "archive" / "2026-10-28" / "memory.md").read_text(encoding="utf-8")
    assert "cats original assistant 1" not in (early_dir / "archive" / "2026-10-28" / "memory.md").read_text(encoding="utf-8")

    # Source session remains untouched.
    assert history(client, source) == before_source


def test_branch_validation_and_native_codex_mid_history_rejection(queue_app, monkeypatch):
    from src.node_storage.node_memory_store import append_node_memory_entry

    client, _, path = queue_app
    runtime_state_memory_store.replace(path, {"state": "idle"})
    source = create(client, "Branch validation")
    source_dir = session_directory(path, source)
    append_turn(source_dir, 1)
    append_turn(source_dir, 2)
    append_node_memory_entry(
        str(source_dir / "memory.md"),
        str(source_dir / "messages.jsonl"),
        "metadata",
        {
            "id": "meta-tail",
            "role": "metadata",
            "parts": [{
                "type": "structured",
                "data": {
                    "kind": "response_metadata",
                    "scope": "final_assistant",
                    "target": {"type": "message", "message_id": "assistant-2"},
                    "response_metadata": {"model": "test"},
                },
            }],
        },
    )

    before_dirs = set(source_dir.parent.iterdir())
    assert copy(client, source, up_to_message_id="missing-id").status_code == 404
    assert client.post(f"{URL}/{source}/copy", params=GRAPH, json={"up_to_message_id": "   "}).status_code == 422
    assert client.post(f"{URL}/{source}/copy", params=GRAPH, json={"up_to_message_id": "user-1", "extra": 1}).status_code == 422
    assert set(source_dir.parent.iterdir()) == before_dirs

    # Switch node to codex_node with a native thread.
    config = Path(path)
    config.write_text(json.dumps({**json.loads(config.read_text(encoding="utf-8")), "type_id": "codex_node"}), encoding="utf-8")
    write_selected_thread_id(str(source_dir / THREAD_STATE_FILENAME), "source-thread")
    calls = []

    class Client(CodexAppServerClient):
        def __init__(self, command):
            calls.append(command)

        def request(self, method, params, **kwargs):
            calls.append((method, params))
            return {"thread": {"id": "forked-tail-thread"}}

        def close(self):
            calls.append("closed")

    monkeypatch.setattr("nodes.codex_node.runtime.app_server_client.CodexAppServerClient", Client)
    monkeypatch.setattr("src.harness.install_manager.resolve_command", lambda *_: "test-codex")

    # Mid-history branch creates a fresh unattached Codex session seeded with truncated history.
    from src.harness.branch_context import build_branch_context_prompt, has_branch_context_seed
    mid = copy(client, source, up_to_message_id="assistant-1")
    assert mid.status_code == 200, mid.text
    assert not calls
    mid_dir = session_directory(path, mid.json()["id"])
    assert not (mid_dir / THREAD_STATE_FILENAME).exists()
    assert has_branch_context_seed(mid_dir)
    seed_prompt = build_branch_context_prompt(mid_dir)
    assert "cats original user 1" in seed_prompt
    assert "cats original assistant 1" in seed_prompt
    assert "cats original user 2" not in seed_prompt
    assert "cats original assistant 2" not in seed_prompt

    # Tail branch (even with trailing attached metadata) still succeeds via native fork.
    tail = copy(client, source, up_to_message_id="assistant-2")
    assert tail.status_code == 200, tail.text
    assert tail.json()["title"] == "Branch validation（分支）"
    assert read_selected_thread_id(str(session_directory(path, tail.json()["id"]) / THREAD_STATE_FILENAME)) == "forked-tail-thread"
    assert not has_branch_context_seed(session_directory(path, tail.json()["id"]))
