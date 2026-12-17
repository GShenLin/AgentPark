"""Restarting an interrupted delegation continues one conversation turn."""
import json

import pytest

from nodes.acp_agent_node import Node
from src.harness.contracts import HarnessResult
from src.harness.process_manager import HarnessProcesses
from src.message_protocol import build_text_envelope
from src.node_storage.node_memory_conversation import read_conversation
from src.node_storage.node_message_delivery import delivery_owns_input_persistence, persist_delivered_message
from src.web_backend.restart_pending_messages import build_restart_pending_messages
from src.web_backend.restart_recovery_contract import build_restart_checkpoint


@pytest.mark.parametrize("source", ["group_task", "group_task_help", "group_task_feedback"])
def test_group_delivery_survives_two_restarts(tmp_path, source):
    node = tmp_path / "project" / "leader"
    session_id = "a" * 32
    session = node / "sessions" / session_id
    session.mkdir(parents=True)
    path = str(node / "config.json")
    item = {"source": source, "session_id": session_id, "trace_id": "report-1",
            "payload": build_text_envelope("report", role="user")}
    tag = {"restart_id": "restart", "graph_id": "project", "node_id": "leader"}
    checkpoint = build_restart_checkpoint(
        **tag, type_id="acp_agent_node", config_path=path, graphs_dir=str(tmp_path),
        runtime_state={"state": "working", "inflight_sessions": {session_id: item}},
    )
    assert delivery_owns_input_persistence(item)
    assert persist_delivered_message(path, item)
    for owner in ("second", "third"):
        recovered, = build_restart_pending_messages(path, tag, checkpoint, [session_id], {}, owner)
        assert delivery_owns_input_persistence(recovered)
        assert not persist_delivered_message(path, recovered)

    # An independent follow-up with identical text still belongs in the history.
    followup = {**item, "trace_id": "report-2", "payload": build_text_envelope("report", role="user")}
    assert persist_delivered_message(path, followup)
    rows = (session / "messages.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(row)["id"] for row in rows] == [item["payload"]["id"], followup["payload"]["id"]]
    assert not (node / "messages.jsonl").exists()


def test_replayed_history_preserves_progress_across_archive_and_active_file(tmp_path):
    original = build_text_envelope("report", role="user")
    progress = build_text_envelope("checking", role="assistant_progress")
    answer = build_text_envelope("done", role="assistant")
    archive = tmp_path / "archive" / "2026-12-17"
    archive.mkdir(parents=True)
    (archive / "messages.jsonl").write_text(json.dumps(original) + "\n", encoding="utf-8")
    active = tmp_path / "messages.jsonl"
    raw = "".join(json.dumps(record, sort_keys=True) + "\n" for record in [progress, original, original, answer])
    active.write_text(raw, encoding="utf-8")
    paths = str(tmp_path / "memory.md"), str(active)
    for turn_id in ("", original["id"]):
        rows = read_conversation(*paths, running=False, turn_id=turn_id)
        assert [row["id"] for row in rows] == [original["id"], progress["id"], answer["id"]]
    assert active.read_text(encoding="utf-8") == raw


def test_acp_recovery_marks_original_feedback_without_mutating_it(tmp_path, monkeypatch):
    prompts = []

    def execute(harness_id, context, text):
        prompts.append(text)
        assert context.values["input_envelope"]["parts"][0]["text"] == "report"
        return HarnessResult("done", {})

    monkeypatch.setattr(HarnessProcesses.instance(), "execute", execute)
    ctx = {"node_config_path": str(tmp_path / "config.json"), "source": "group_task_feedback"}
    message = build_text_envelope("report", role="user")
    node = Node()
    node.on_input(message, ctx)
    node.on_input(message, {**ctx, "restart_recovery": {"restart_id": "restart"}})
    assert prompts[0] == "report"
    assert "restart recovery" in prompts[1] and prompts[1].endswith("report")
