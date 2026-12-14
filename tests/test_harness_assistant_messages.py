"""Completed native messages become durable independently of task completion."""
import json
from types import SimpleNamespace

import pytest

from src.harness.contracts import HarnessContext
from src.harness.execution import execution_session
from src.harness.adapters.hermes_agent import HermesEvents
from src.harness.events import HarnessEvents
from src.web_backend.node_live_output import NodeLiveOutputStore
from src.web_backend.node_live_event_publisher import build_coalesced_live_payload
from src.web_backend.node_runtime_event_sink import NodeRuntimeEventSink


def records(root):
    return [json.loads(line) for line in (root / "messages.jsonl").read_text(encoding="utf-8").splitlines()]


def test_native_messages_persist_before_live_handoff_and_keep_tools_alive(tmp_path):
    store = NodeLiveOutputStore()
    sink = NodeRuntimeEventSink("g", "n", "hermes_agent_node", str(tmp_path / "config.json"),
        "run", 0, "", lambda *a, **k: None, lambda *a: None,
        update_live_output=store.update, update_live_thinking=store.update_thinking,
        publish_live_event=store.publish_event, publish_completion_event=store.publish_completion_event)
    observed = []

    def consume(event):
        if event["type"] == "node_assistant_message_committed":
            # A client can fetch history as soon as it receives the event.
            assert records(tmp_path)[-1]["id"] == event["message_id"]
            observed.append(event["text"])
        sink.handle(event)

    context = HarnessContext(str(tmp_path / "config.json"), str(tmp_path),
                             {"task_id": "run", "stream_callback": consume})
    try:
        with execution_session("hermes_agent", "p", SimpleNamespace(state_dir=tmp_path / "native", cancel_source=None), context) as events:
            events.text_delta("first\n\nparagraph")
            assert not (tmp_path / "messages.jsonl").exists()  # Whitespace is not a boundary.
            events.tool(call_id="tool", name="work", phase="running", value={})
            events.assistant_message("a1", "first\n\nparagraph")
            assert events.started and store.get("g", "n")["is_streaming"]
            assert store.get("g", "n")["text"] == ""
            events.text_delta("next")
            assert store.get("g", "n")["text"] == "next"
            events.assistant_message("a2", "next")
            events.tool(call_id="tool", name="work", phase="completed", value="ok")
            result = events.done("next", message_id="a2")
            assert result.metadata["assistant_message_id"] in sink.committed_assistant_ids
        assert observed == ["first\n\nparagraph", "next"]
        assert [m["role"] for m in records(tmp_path)] == ["assistant", "assistant"]
        assert all(m["trace_id"] == "run" for m in records(tmp_path))
    finally:
        sink.close()


def test_persistence_failure_does_not_publish_a_false_commit(tmp_path, monkeypatch):
    import src.harness.assistant_messages as persistence
    def fail(*args):
        raise OSError("disk full")
    monkeypatch.setattr(persistence, "append_node_memory_entry_once", fail)
    emitted = []
    context = HarnessContext(str(tmp_path / "config.json"), str(tmp_path), {"stream_callback": emitted.append})
    with execution_session("hermes_agent", "p", SimpleNamespace(state_dir=tmp_path, cancel_source=None), context) as events:
        with pytest.raises(OSError, match="disk full"):
            events.assistant_message("a1", "answer")
    assert not emitted


def test_missed_commit_frame_recovers_boundary_even_for_identical_text():
    store = NodeLiveOutputStore()
    store.update("g", "n", "same", delta="same")
    before = store.get("g", "n")
    store.publish_event("g", "n", "node_assistant_message_committed", {"message_id": "a1"})
    store.update("g", "n", "samesame", delta="same")
    recovered = build_coalesced_live_payload("g", "n", before, store.get("g", "n"))
    assert recovered["stream_type"] == "snapshot"
    assert recovered["live_message"] == "same"
    assert recovered["committed_message_id"] == "a1"


def test_result_must_reference_the_exact_committed_message():
    parser = HermesEvents(HarnessEvents("hermes_agent", "p", None))
    parser.handle(json.dumps({"type": "assistant_message", "id": "a1", "text": "one"}))
    for event in [
        {"type": "assistant_message", "id": "a1", "text": "one"},
        {"type": "result", "message_id": "a1", "text": "different"},
        {"type": "result", "message_id": "missing", "text": "one"},
    ]:
        with pytest.raises(ValueError):
            parser.handle(json.dumps(event))


def test_committed_message_removes_partial_text_across_redirects():
    store = NodeLiveOutputStore()
    store.publish_event("g", "n", "node_response_started", {"input_message_ids": ["u1"]})
    store.update("g", "n", "first", delta="first")
    store.publish_event("g", "n", "node_response_started", {"input_message_ids": ["u2"]})
    store.update("g", "n", "firstsecond", delta="second")
    store.publish_event("g", "n", "node_assistant_message_committed", {"message_id": "a1"})
    assert store.get("g", "n")["text"] == ""
    assert store.get("g", "n")["completed_responses"][0]["text"] == ""
