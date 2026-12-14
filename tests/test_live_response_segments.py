"""Exercise redirects as presentation boundaries without restarting a task."""
from types import SimpleNamespace

import pytest

from src.harness.node import HarnessNode
from src.message_protocol import build_text_envelope
from src.web_backend.node_live_event_publisher import build_coalesced_live_payload
from src.web_backend.node_live_output import NodeLiveOutputStore
from src.web_backend.node_live_payload import build_live_output_payload
from src.web_backend.node_runtime_event_sink import NodeRuntimeEventSink


def start(store, *ids):
    store.publish_event("g", "n", "node_response_started", {
        "input_message_ids": list(ids), "input_trace_id": f"trace-{ids[-1]}",
    }, trace_id="execution")


def test_redirect_splits_answer_thinking_and_tools_and_snapshot_recovers_all_segments():
    store = NodeLiveOutputStore()
    start(store, "u1")
    store.update("g", "n", "第一段😀", delta="第一段😀", trace_id="execution")
    store.update_thinking("g", "n", "想法一", delta="想法一")
    store.update_activity("g", "n", {"id": "tool1", "type": "tool_call", "status": "running"})
    previous = store.get("g", "n")
    start(store, "u2")
    store.update("g", "n", "第一段😀新回复", delta="新回复", trace_id="execution")
    store.update_thinking("g", "n", "想法一想法二", delta="想法二")
    current = store.get("g", "n")
    assert current["text"] == "新回复"
    assert current["thinking_text"] == "想法二"
    assert current["activity_blocks"] == []
    closed, = current["completed_responses"]
    assert closed["text"] == "第一段😀"
    assert closed["thinking_text"] == "想法一"
    assert closed["input_message_ids"] == ["u1"]
    assert closed["activity_blocks"][0]["id"] == "tool1"
    # A coalescer may skip the boundary frame and must still reset the client.
    frame = build_coalesced_live_payload("g", "n", previous, current)
    assert frame["stream_type"] == "snapshot"
    assert frame["live_message"] == "新回复"
    assert frame["response_input_message_ids"] == ["u2"]
    assert frame["completed_responses"] == [closed]
    recovered = build_live_output_payload("g", "n", current, snapshot=True)
    assert recovered["completed_responses"] == frame["completed_responses"]
    store.update("g", "n", "第一段😀新回复继续", delta="继续", trace_id="execution")
    delta = build_coalesced_live_payload("g", "n", current, store.get("g", "n"))
    assert delta["stream_type"] == "delta"
    assert delta["live_delta"] == "继续"
    assert "completed_responses" not in delta


def test_multiple_redirects_native_replacements_and_batched_inputs():
    store = NodeLiveOutputStore()
    start(store, "u1")
    store.update("g", "n", "old", delta="old")
    start(store, "u2", "u3")
    store.update("g", "n", "replacement", delta="replacement")
    assert store.get("g", "n")["text"] == "replacement"
    start(store, "u4")
    store.update("g", "n", "replacementlast", delta="last")
    current = store.get("g", "n")
    assert current["text"] == "last"
    assert [item["text"] for item in current["completed_responses"]] == ["old", "replacement"]
    assert current["completed_responses"][1]["input_message_ids"] == ["u2", "u3"]
    store.publish_completion_event("g", "n", "node_message_done", {"text": "final"})
    assert not store.get("g", "n").get("completed_responses")
    start(store, "next")
    store.update("g", "n", "fresh", delta="fresh")
    assert store.get("g", "n")["text"] == "fresh"


def test_late_and_delayed_tools_update_the_original_response():
    store = NodeLiveOutputStore()
    start(store, "u1")
    store.update_activity("g", "n", {"id": "old", "type": "tool_call", "status": "running"})
    start(store, "u2")
    before = store.get("g", "n")
    store.update_activity("g", "n", {"id": "old", "type": "tool_call", "status": "completed"})
    store.update_activity("g", "n", {"id": "delayed", "type": "tool_call", "response_id": "u1"})
    current = store.get("g", "n")
    assert current["activity_blocks"] == []
    assert current["completed_responses"][0]["activity_blocks"][0]["status"] == "completed"
    assert current["completed_responses"][0]["activity_blocks"][1]["id"] == "delayed"
    assert build_coalesced_live_payload("g", "n", before, current)["stream_type"] == "snapshot"
    store.remove_activity("g", "n", "old")
    assert [block["id"] for block in store.get("g", "n")["completed_responses"][0]["activity_blocks"]] == ["delayed"]


def test_harness_emits_boundary_on_consumption_not_on_enqueue(tmp_path, monkeypatch):
    from src.harness.process_manager import HarnessProcesses

    original = build_text_envelope("original", role="user")
    followup = build_text_envelope("followup", role="user")
    batches = iter([[], [{"payload": followup}]])
    events = []

    class Execution:
        def execute(self, harness_id, context, text):
            assert len(events) == 1
            consume = context.values["consume_user_inputs"]
            assert consume() == []
            assert len(events) == 1
            assert consume() == ["followup"]
            assert [event["input_message_ids"] for event in events] == [[original["id"]], [followup["id"]]]
            return SimpleNamespace(text="done", metadata={})

    monkeypatch.setattr(HarnessProcesses, "instance", lambda: Execution())
    node = HarnessNode()
    node.live_user_input = True
    node.on_input(original, {"node_config_path": str(tmp_path / "config.json"), "stream_callback": events.append,
                             "consume_pending_user_inputs": lambda: next(batches)})


def test_runtime_sink_forwards_and_validates_response_boundary():
    calls = []
    sink = NodeRuntimeEventSink("g", "n", "hermes_agent_node", "", "root", 0, "",
        lambda *args, **kw: None, lambda *args: None,
        publish_live_event=lambda *args, **kw: calls.append((args, kw)))
    try:
        sink.handle({"type": "node_response_started", "input_message_ids": ["u1"]})
        assert sink.response_id == "u1"
        assert calls[0][0][2] == "node_response_started"
        assert calls[0][1]["trace_id"] == "root"
        with pytest.raises(ValueError, match="input_message_ids"):
            sink.handle({"type": "node_response_started", "input_message_ids": []})
    finally:
        sink.close()
