from __future__ import annotations

import builtins
import json
from pathlib import Path

import pytest

from src.web_backend import turn_audit_index, turn_audit_query
from tests.test_turn_audit_query import TRACE_ID, _build_complete_turn, _write_jsonl


@pytest.fixture
def audit(tmp_path, monkeypatch):
    monkeypatch.setattr(turn_audit_index, "get_workspace_cache_dir", lambda: str(tmp_path / ".cache"))
    root, tools = _build_complete_turn(tmp_path)
    return root, root / "default" / "Agent1", tools


def catalog(root: Path, **kwargs):
    return turn_audit_query.list_turn_audits(
        memories_root=str(root), start_date_text="2026-07-27", end_date_text="2026-07-27", **kwargs,
    )


def test_reopening_uses_persisted_summaries_without_reading_logs(audit, monkeypatch):
    root, _, _ = audit
    expected = catalog(root)

    def unexpected_read(*args, **kwargs):
        pytest.fail("unchanged audit sources must not be read again")

    monkeypatch.setattr(turn_audit_query, "_load_turns", unexpected_read)
    monkeypatch.setattr(turn_audit_query, "read_node_messages", unexpected_read)
    # Every catalog call constructs a new index/SQLite connection, as after a
    # backend restart. Reuse must not depend on a process-local Python cache.
    assert catalog(root) == expected


def test_runtime_append_rebuilds_only_changed_session(audit, monkeypatch):
    root, directory, _ = audit
    other = root / "default" / "Agent2" / "runtime_events.jsonl"
    other.parent.mkdir(parents=True)
    other.write_bytes((directory / "runtime_events.jsonl").read_bytes())
    assert len(catalog(root)["turns"]) == 2
    with (directory / "runtime_events.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "trace_id": "new_trace", "ts": "2026-07-27T12:00:00+08:00", "event": "runtime_notice",
            "runtime_event": {"stage": "node_run_start"},
        }) + "\n")
    original = turn_audit_query._load_turns
    reads = []

    def tracked(path, *args, **kwargs):
        reads.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(turn_audit_query, "_load_turns", tracked)
    assert len(catalog(root)["turns"]) == 3
    assert reads == [str(directory / "runtime_events.jsonl")]


@pytest.mark.parametrize("location", ["messages.jsonl", "archive/2026-07-27/messages.jsonl"])
def test_message_creation_update_and_deletion_invalidate_text_only(audit, monkeypatch, location):
    root, directory, _ = audit
    catalog(root)

    def unexpected_runtime_read(*args, **kwargs):
        pytest.fail("message changes must not reparse runtime history")

    monkeypatch.setattr(turn_audit_query, "_load_turns", unexpected_runtime_read)
    message_path = directory / location
    _write_jsonl(message_path, [{
        "id": "user-message", "trace_id": TRACE_ID, "role": "user", "parts": [{"type": "text", "text": "新问题"}],
    }])
    assert catalog(root)["turns"][0]["question"] == "新问题"
    _write_jsonl(message_path, [{
        "id": "user-message", "trace_id": TRACE_ID, "role": "user", "parts": [{"type": "text", "text": "已更新的问题"}],
    }])
    assert catalog(root)["turns"][0]["question"] == "已更新的问题"
    message_path.unlink()
    expected = "请修改示例代码" if location == "messages.jsonl" else ""
    assert catalog(root)["turns"][0]["question"] == expected


def test_summary_hydrates_only_required_artifacts_and_tracks_them(audit, monkeypatch):
    root, directory, _ = audit
    runtime = directory / "runtime_events.jsonl"
    rows = [json.loads(line) for line in runtime.read_text(encoding="utf-8").splitlines()]
    artifact = directory / "runtime_event_artifacts" / "summary.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text(json.dumps({"status": "failed", "error": "first error"}), encoding="utf-8")
    reference = {"type": "runtime_event_artifact", "artifact_path": "runtime_event_artifacts/summary.json"}
    rows[-1]["runtime_event"]["message_artifact"] = reference
    unused = directory / "runtime_event_artifacts" / "unused-tool-result.json"
    rows[1]["runtime_event"]["arguments"] = {**reference, "artifact_path": str(unused)}
    _write_jsonl(runtime, rows)
    original_open = builtins.open

    def guarded_open(path, *args, **kwargs):
        assert Path(path) != unused, "list queries must not load tool bodies"
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)
    assert catalog(root)["turns"][0]["error"] == "first error"
    artifact.write_text(json.dumps({"status": "completed", "error": ""}), encoding="utf-8")
    assert catalog(root)["turns"][0]["status"] == "completed"
    assert catalog(root)["turns"][0]["error"] == ""


def test_runtime_truncation_and_deletion_do_not_return_old_turns(audit):
    root, directory, _ = audit
    assert catalog(root)["turns"]
    runtime = directory / "runtime_events.jsonl"
    runtime.write_text("", encoding="utf-8")
    assert catalog(root)["turns"] == []
    runtime.unlink()
    assert catalog(root)["turns"] == []


def test_same_size_runtime_replacement_invalidates_summaries(audit):
    root, directory, _ = audit
    assert catalog(root)["turns"][0]["provider_id"] == "openai"
    runtime = directory / "runtime_events.jsonl"
    before = runtime.read_bytes()
    after = before.replace(b"openai", b"doubao")
    assert len(before) == len(after)
    runtime.write_bytes(after)
    assert catalog(root)["turns"][0]["provider_id"] == "doubao"


def test_empty_assistant_message_does_not_use_runtime_answer(audit):
    root, directory, _ = audit
    runtime = directory / "runtime_events.jsonl"
    with runtime.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "trace_id": TRACE_ID, "event": "node_message_done", "ts": "2026-07-27T08:00:04+08:00",
            "runtime_event": {"text_preview": "runtime preview"},
        }) + "\n")
    messages = directory / "archive" / "2026-07-27" / "messages.jsonl"
    rows = [json.loads(line) for line in messages.read_text(encoding="utf-8").splitlines()]
    rows[1]["parts"] = [{"type": "text", "text": ""}]
    _write_jsonl(messages, rows)
    summary = catalog(root)["turns"][0]
    assert summary["answer_preview"] == ""
    assert summary["audit_completeness"] == "partial"


def test_sources_changed_during_projection_are_not_cached(audit, monkeypatch):
    root, directory, _ = audit
    original = turn_audit_query._load_turns
    reads = []

    def changing_source(path, *args, **kwargs):
        reads.append(path)
        result = original(path, *args, **kwargs)
        if len(reads) == 1:
            with (directory / "runtime_events.jsonl").open("a", encoding="utf-8") as handle:
                handle.write("\n")
        return result

    monkeypatch.setattr(turn_audit_query, "_load_turns", changing_source)
    expected = catalog(root)
    assert catalog(root) == expected
    assert len(reads) == 2
    assert catalog(root) == expected
    assert len(reads) == 2


def test_detail_filters_trace_before_hydrating_artifacts(audit, monkeypatch):
    root, directory, tools = audit
    runtime = directory / "runtime_events.jsonl"
    with runtime.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"trace_id": "unrelated", "runtime_event": {"text": "large body"}}) + "\n")
    hydrate = turn_audit_query.hydrate_runtime_record
    seen = []

    def tracked(record, *args, **kwargs):
        seen.append(record["trace_id"])
        return hydrate(record, *args, **kwargs)

    monkeypatch.setattr(turn_audit_query, "hydrate_runtime_record", tracked)
    detail = turn_audit_query.get_turn_audit(
        trace_id=TRACE_ID, graph_id="default", node_id="Agent1", memories_root=str(root), tool_calls_path=str(tools),
    )
    assert detail["file_changes"]
    assert seen and set(seen) == {TRACE_ID}
