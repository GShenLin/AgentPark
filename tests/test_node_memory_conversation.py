import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.node_storage import node_memory_conversation as projection
from src.web_backend.node_instance_runtime import NodeInstanceRuntime
from src.web_backend.node_live_output import NodeLiveOutputStore
from src.node_storage.node_memory_store import load_node_conversation
from src.web_backend.mobile_api import MobileApiDomain
from src.node_storage.state_store import _update_node_config_state


def record(key, role, text="body"):
    return {"id": key, "role": role, "parts": [{"type": "text", "text": text}],
            "created_at": "2026-09-27T00:00:00Z"}


def write(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")


@pytest.fixture
def history(tmp_path):
    projection._file_index.cache_clear()
    archive = tmp_path / "archive" / "2026-09-26" / "messages.jsonl"
    active = tmp_path / "messages.jsonl"
    rows = [record("u1", "user"), record("p1", "assistant_progress", "PROCESS"),
            record("m1", "metadata", "DETAIL" * 10000), record("a1", "assistant")]
    write(archive, rows[:3])
    write(active, [rows[3], record("u2", "user"), record("t2", "tool", "TOOL")])
    return tmp_path, active, archive


def read(history, **kwargs):
    root, active, _ = history
    return load_node_conversation(str(root / "memory.md"), str(active), running=kwargs.pop("running", False), **kwargs)


def test_all_turn_bodies_visible_but_process_absent_even_while_running(history):
    messages = read(history, running=True)
    assert [m["id"] for m in messages] == ["u1", "p1", "a1", "u2"]
    assert messages[0]["turn_summary"]["item_count"] == 1
    assert messages[0]["turn_summary"]["has_metadata"] is True
    assert messages[0]["turn_summary"]["running"] is False
    assert messages[-1]["turn_summary"]["running"] is True
    assert "DETAIL" not in json.dumps(messages)
    assert "TOOL" not in json.dumps(messages)


def test_details_load_only_requested_turn_across_archive_boundary(history):
    assert [m["id"] for m in read(history, turn_id="u1")] == ["u1", "p1", "m1", "a1"]
    assert [m["id"] for m in read(history, turn_id="u2")] == ["u2", "t2"]
    with pytest.raises(KeyError):
        read(history, turn_id="missing")


def test_legacy_tool_dump_is_empty_only_with_its_exact_metadata_copy(history):
    from nodes.agent_message_adapter import build_response_metadata_message

    _, active, archive = history
    result = {"response": "", "response_metadata": {"runtime_tool_calls": [{"output": "执行记录"}]}}
    old_text = json.dumps(result, ensure_ascii=False)
    write(archive, [record("u", "user"), record("a", "assistant", old_text)])
    metadata = build_response_metadata_message(result, scope="final_assistant", target_message_id="a")
    write(active, [metadata, record("b", "assistant", old_text)])
    originals = (archive.read_bytes(), active.read_bytes())
    for rows in (read(history), read(history, turn_id="u")):
        by_id = {row["id"]: row for row in rows}
        assert by_id["a"]["parts"] == [{"type": "text", "text": ""}]
        assert by_id["b"]["parts"][0]["text"] == old_text
    assert read(history, turn_id="u")[2]["parts"] == metadata["parts"]
    assert originals == (archive.read_bytes(), active.read_bytes())
    write(archive, [record("u", "user"), record("a", "assistant", "actual answer")])
    assert read(history)[1]["parts"][0]["text"] == "actual answer"


def test_all_completed_messages_remain_visible_when_more_answers_arrive(history):
    _, active, _ = history
    with active.open("a", encoding="utf-8") as handle:
        for row in [record("p2", "assistant_progress", "first"), record("a2", "assistant", "second"),
                    record("p3", "assistant_progress", "third"), record("a3", "assistant", "last")]:
            handle.write(json.dumps(row) + "\n")
    messages = read(history, running=True)
    assert [m["id"] for m in messages] == ["u1", "p1", "a1", "u2", "p2", "a2", "p3", "a3"]
    assert messages[3]["turn_summary"]["tool_count"] == 0
    assert "TOOL" not in json.dumps(messages)


def test_warm_projection_does_not_decode_process_payloads(history, monkeypatch):
    expected = read(history)
    def unexpected_parse(*args, **kwargs):
        raise AssertionError("Unchanged history must use the lightweight index")
    monkeypatch.setattr(projection, "parse_record_line", unexpected_parse)
    assert read(history) == expected


def test_append_delete_and_restore_invalidate_index_without_changing_older_revision(history):
    _, active, _ = history
    before = read(history)
    saved = active.read_text(encoding="utf-8")
    with active.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record("a2", "assistant", "finished")) + "\n")
    after = read(history)
    assert after[-1]["id"] == "a2"
    assert before[0]["turn_summary"]["revision"] == after[0]["turn_summary"]["revision"]
    assert before[-1]["turn_summary"]["revision"] != after[-2]["turn_summary"]["revision"]
    active.write_text(saved, encoding="utf-8")
    assert read(history) == before


def test_invalid_history_is_reported(history):
    _, active, _ = history
    active.write_text('{"broken":\n', encoding="utf-8")
    with pytest.raises(ValueError, match="invalid JSONL"):
        read(history)


def test_progress_segments_follow_assistant_commits_across_files(history):
    _, active, archive = history
    first = record("t1", "tool")
    first["parts"] = [{"type": "tool_call", "name": "first"}]
    second = record("t2", "tool")
    second["parts"] = [{"type": "tool_call", "name": "second"},
                       {"type": "tool_call", "name": "third"}]
    write(archive, [record("u1", "user"), first, record("p1", "assistant_progress")])
    tail = [second, record("c1", "commentary"), record("m1", "metadata"),
            record("s1", "system"), record("a1", "assistant")]
    write(active, tail)
    expected = [
        {"after_message_id": None, "item_count": 1, "tool_count": 1},
        {"after_message_id": "p1", "item_count": 2, "tool_count": 2},
        {"after_message_id": "a1", "item_count": 0, "tool_count": 0},
    ]
    before = read(history, running=True)[0]["turn_summary"]
    assert before["progress_segments"] == expected
    assert before["running"] is True
    tail += [record("t3", "tool"), record("p2", "assistant_progress")]
    write(active, tail)
    after = read(history, running=True)[0]["turn_summary"]
    assert after["revision"] != before["revision"]
    assert after["progress_segments"] == expected[:2] + [
        {"after_message_id": "a1", "item_count": 1, "tool_count": 0},
        {"after_message_id": "p2", "item_count": 0, "tool_count": 0},
    ]
    finished = read(history)[0]["turn_summary"]
    assert finished["progress_segments"] == after["progress_segments"]
    assert finished["running"] is False
    assert [m["id"] for m in read(history, turn_id="u1")] == [
        "u1", "t1", "p1", "t2", "c1", "m1", "s1", "a1", "t3", "p2",
    ]


def test_progress_segments_reset_per_turn_and_keep_empty_boundaries(history):
    _, active, archive = history
    write(archive, [record("u1", "user"), record("a1", "assistant"),
                    record("a2", "agent")])
    write(active, [record("u2", "user"), record("t2", "tool"), record("v1", "voice")])
    messages = read(history, running=True)
    assert messages[0]["turn_summary"]["progress_segments"] == [
        {"after_message_id": key, "item_count": 0, "tool_count": 0}
        for key in (None, "a1", "a2")
    ]
    latest = next(m for m in messages if m["id"] == "u2")["turn_summary"]
    assert latest["progress_segments"] == [
        {"after_message_id": None, "item_count": 1, "tool_count": 0},
    ]
    assert latest["running"] is True
    assert messages[0]["turn_summary"]["running"] is False


def test_http_projection_and_explicit_turn_contract(history):
    root, active, _ = history
    config = root / "config.json"
    config.write_text(json.dumps({"state": "working"}), encoding="utf-8")
    _update_node_config_state(str(config), "working")
    graph = SimpleNamespace(
        _sanitize_graph_id=lambda value: value,
        _resolve_existing_node_id=lambda graph_id, node_id: node_id,
        _node_config_path=lambda *args: str(config),
        _node_memory_path=lambda *args: str(root / "memory.md"),
        _node_messages_path=lambda *args: str(active),
    )
    live = NodeLiveOutputStore()
    for user_id, cumulative, delta in [("u1", "old-answer", "old-answer"), ("u2", "old-answernew-answer", "new-answer")]:
        live.publish_event("default", "Agent", "node_response_started", {"input_message_ids": [user_id]})
        live.update("default", "Agent", cumulative, delta=delta)
    core = SimpleNamespace(node_live_outputs=live)
    runtime = NodeInstanceRuntime(SimpleNamespace(core=core, graph_runtime=graph))
    core.node_ops = runtime
    app = FastAPI()
    app.get("/memory/{node_id}")(runtime.get_node_instance_memory)
    app.get("/live/{node_id}")(runtime.get_node_instance_live)
    client = TestClient(app)
    result = client.get("/memory/Agent?graph_id=default&history_mode=conversation")
    assert result.status_code == 200
    payload = result.json()
    assert payload["history_complete"] is True
    assert payload["text"] == ""
    assert [m["id"] for m in payload["messages"]] == ["u1", "p1", "a1", "u2"]
    assert payload["messages"][-1]["turn_summary"]["running"] is True
    live_payload = client.get("/live/Agent?graph_id=default").json()
    mobile = MobileApiDomain(core)
    mobile_payload = mobile._mobile_node_conversation_snapshot("default", "Agent")
    for snapshot in (payload, live_payload, mobile_payload):
        assert snapshot["live_message"] == "new-answer"
        assert snapshot["response_input_message_ids"] == ["u2"]
        assert snapshot["completed_responses"][0]["text"] == "old-answer"
    details = client.get("/memory/Agent?history_mode=turn_details&turn_id=u1")
    assert [m["id"] for m in details.json()["messages"]] == ["u1", "p1", "m1", "a1"]
    assert client.get("/memory/Agent?history_mode=turn_details").status_code == 400
    assert client.get("/memory/Agent?history_mode=conversation&turn_id=u1").status_code == 400
    assert client.get("/memory/Agent?history_mode=turn_details&turn_id=missing").status_code == 404
    mobile = MobileApiDomain(core)
    assert mobile._mobile_node_conversation_snapshot("default", "Agent")["messages"] == payload["messages"]
    mobile_details = mobile._mobile_node_conversation_snapshot("default", "Agent", "turn_details", "u1")
    assert mobile_details["messages"] == details.json()["messages"]
