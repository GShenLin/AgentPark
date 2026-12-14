import json

from src.node_storage import node_conversation_usage as usage_store
from src.node_storage.node_memory_conversation import read_conversation
from src.web_backend.turn_audit_query import get_turn_audit


def write(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


def notice(trace, index, usage=None):
    payload = {"request_index": index}
    if usage is not None:
        payload["usage"] = usage
    return {
        "ts": "2026-12-03T14:00:00+08:00", "trace_id": trace,
        "runtime_event": {"type": "runtime_notice", "provider": "openai",
                          "stage": "provider_request_summary" if usage is None else "provider_request_completed",
                          "message": json.dumps(payload)},
    }


def message(key, role, trace=""):
    return {"id": key, "role": role, "trace_id": trace, "parts": [{"type": "text", "text": key}]}


def test_chat_totals_match_full_chain_audit_per_final_trace_including_partial_usage(tmp_path):
    root = tmp_path / "memories"
    directory = root / "graph" / "node"
    memory = directory / "memory.md"
    path = directory / "messages.jsonl"
    write(path, [message("user", "user", "steering"), message("progress", "assistant_progress", "first"),
                 message("answer", "assistant", "first"), message("second-answer", "agent", "second"),
                 message("no-usage", "assistant", "missing")])
    completed = notice("first", 1, {"input_tokens": 100, "output_tokens": 10})
    write(directory / "runtime_events.jsonl", [completed, completed,
          notice("first", 2, {"input_tokens": 200}), notice("first", 3),
          notice("first", 4, {"input_tokens": -1, "output_tokens": True}),
          notice("second", 1, {"input_tokens": 0, "output_tokens": 2})])

    for turn_id in ("", "user"):
        messages = read_conversation(str(memory), str(path), running=True, turn_id=turn_id)
        by_id = {item["id"]: item for item in messages}
        for key, trace in [("answer", "first"), ("second-answer", "second")]:
            audit = get_turn_audit(trace_id=trace, graph_id="graph", node_id="node", memories_root=str(root))
            usage = by_id[key]["token_usage"]
            assert usage == {**audit["token_usage"], "model_round_count": len(audit["model_rounds"])}
        assert by_id["answer"]["token_usage"] == {
            "input_tokens": {"total": 300, "reported_rounds": 2},
            "output_tokens": {"total": 10, "reported_rounds": 1}, "model_round_count": 4,
        }
        assert by_id["no-usage"]["token_usage"] == {
            "input_tokens": {"total": None, "reported_rounds": 0},
            "output_tokens": {"total": None, "reported_rounds": 0}, "model_round_count": 0,
        }
        assert "token_usage" not in by_id["progress"]
        assert "token_usage" not in by_id["user"]
    assert "token_usage" not in path.read_text(encoding="utf-8")


def test_usage_index_refreshes_on_log_changes_and_isolates_sessions(tmp_path, monkeypatch):
    original = tmp_path / "node"
    session = original / "sessions" / ("a" * 32)
    path = original / "runtime_events.jsonl"
    write(path, [notice("same", 1, {"input_tokens": 10, "output_tokens": 1})])
    write(session / "runtime_events.jsonl", [notice("same", 1, {"input_tokens": 20, "output_tokens": 2})])
    assert usage_store.conversation_token_usage(str(original))["same"]["input_tokens"]["total"] == 10
    assert usage_store.conversation_token_usage(str(session))["same"]["input_tokens"]["total"] == 20
    with monkeypatch.context() as patch:
        patch.setattr(usage_store, "iter_jsonl", lambda *_: (_ for _ in ()).throw(AssertionError("cache miss")))
        assert usage_store.conversation_token_usage(str(original))["same"]["output_tokens"]["total"] == 1
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(notice("same", 2, {"input_tokens": 30, "output_tokens": 3})) + "\n")
    assert usage_store.conversation_token_usage(str(original))["same"]["input_tokens"]["total"] == 40
    write(path, [notice("same", 1, {"input_tokens": 5, "output_tokens": 0})])
    assert usage_store.conversation_token_usage(str(original))["same"]["input_tokens"]["total"] == 5


def test_archived_answer_uses_hydrated_runtime_usage_without_loading_process(tmp_path):
    archive = tmp_path / "archive" / "2026-12-01" / "messages.jsonl"
    write(archive, [message("user", "user"), message("answer", "assistant", "run")])
    artifact = tmp_path / "runtime_artifacts" / "response.json"
    artifact.parent.mkdir()
    artifact.write_text(json.dumps({"request_index": 1, "usage": {"input_tokens": 42, "output_tokens": 7}}), encoding="utf-8")
    record = notice("run", 1)
    record["runtime_event"]["stage"] = "provider_request_completed"
    record["runtime_event"]["message_artifact"] = {
        "type": "runtime_event_artifact", "artifact_path": str(artifact),
    }
    write(tmp_path / "runtime_events.jsonl", [record])
    messages = read_conversation(str(tmp_path / "memory.md"), str(tmp_path / "messages.jsonl"), running=False)
    assert messages[-1]["token_usage"]["input_tokens"]["total"] == 42
    assert messages[-1]["token_usage"]["output_tokens"]["total"] == 7
