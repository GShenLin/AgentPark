"""Native completion events must commit independent dialogue blocks."""
import json

import pytest

from src.harness.contracts import HarnessContext
from src.harness.events import HarnessEvents
from src.harness.assistant_messages import persisting_event_handler
from src.web_backend.node_live_output import NodeLiveOutputStore
from src.web_backend.node_runtime_event_sink import NodeRuntimeEventSink


def driver(kind, callback):
    events = HarnessEvents(kind, "p", callback)
    if kind == "codex":
        from nodes.codex_node.runtime.live_bridge import CodexLiveBridge
        bridge = CodexLiveBridge(callback)
        def send(text, index):
            bridge.handle({"method": "item/agentMessage/delta", "params": {"itemId": str(index), "delta": text}})
            bridge.handle({"method": "item/completed", "params": {"item": {"type": "agentMessage", "id": str(index), "text": text}}})
        return send, bridge.emit_done
    if kind == "claude":
        from src.harness.claude_sdk import ensure_sdk_on_path
        ensure_sdk_on_path()
        pytest.importorskip("claude_agent_sdk")
        from claude_agent_sdk import AssistantMessage, TextBlock
        from nodes.claude_node.runtime.live_bridge import ClaudeLiveBridge
        bridge = ClaudeLiveBridge(callback)
        return lambda text, index: bridge.handle(AssistantMessage(content=[TextBlock(text=text)], model="test")), bridge.emit_done
    if kind == "pi":
        from src.harness.adapters.pi import PiEvents
        parser = PiEvents(events)
        def send(text, index):
            parser.handle(json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": text}}))
            parser.handle(json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": text}]}}))
        return send, lambda text: events.done(text).metadata
    if kind in {"deepseek_harness", "minimax_code", "opencode"}:
        from src.harness.acp_events import AcpEvents
        parser = AcpEvents(events)
        parser.bind("s")
        def send(text, index):
            parser.handle({"sessionId": "s", "update": {"sessionUpdate": "agent_message_chunk", "messageId": str(index), "content": {"type": "text", "text": text}}})
        return send, lambda text: parser.finish({"stopReason": "end_turn"}).metadata
    if kind == "antigravity":
        from src.harness.adapters.antigravity_events import AntigravityEvents
        parser = AntigravityEvents(events, model="m", conversation="s", on_init=lambda value: None)
        parser.initialized = True
        def send(text, index):
            parser.handle(json.dumps({"event": "step_update", "step_update": {"conversation_id": "s", "step_index": index, "step_type": "agent_response", "state": "DONE", "text_delta": text}}))
        return send, lambda text: events.done(text).metadata
    if kind == "openclaw":
        from src.harness.adapters.openclaw_progress import OpenClawProgress
        parser = OpenClawProgress(events)
        def send(text, index):
            parser.handle({"runId": "r", "seq": index, "stream": "item", "data": {"kind": "preamble", "phase": "end", "itemId": str(index), "progressText": text}})
        return send, lambda text: events.done(text).metadata
    raise AssertionError(kind)


@pytest.mark.parametrize("kind", ["codex", "claude", "pi", "deepseek_harness", "minimax_code", "opencode", "antigravity", "openclaw"])
def test_native_boundaries_persist_two_messages_and_preserve_final_identity(tmp_path, kind):
    live = NodeLiveOutputStore()
    sink = NodeRuntimeEventSink("g", "n", kind, str(tmp_path / "config.json"), "run", 0, "",
        lambda *args, **kw: None, lambda *args: None, update_live_output=live.update,
        publish_live_event=live.publish_event, publish_completion_event=live.publish_completion_event)
    context = HarnessContext(str(tmp_path / "config.json"), str(tmp_path), {"task_id": "run"})
    send, finish = driver(kind, persisting_event_handler(context, sink.handle))
    try:
        send("repeat", 1)
        send("repeat", 2)
        metadata = finish("repeat")
        records = [json.loads(line) for line in (tmp_path / "messages.jsonl").read_text(encoding="utf-8").splitlines()]
        assert len(records) == 2
        assert [row["parts"][0]["text"] for row in records] == ["repeat", "repeat"]
        assert all(row["role"] == "assistant" for row in records)
        assert len({row["id"] for row in records}) == 2
        assert metadata["assistant_message_id"] == records[-1]["id"]
        assert records[-1]["id"] in sink.committed_assistant_ids
        assert live.get("g", "n")["text"] == ""
    finally:
        sink.close()


def test_agent_progress_commits_before_refresh_and_identical_next_buffer_is_visible(tmp_path):
    from nodes.agent_assistant_memory import persist_assistant_progress
    from nodes.agent_stream_runtime import AgentStreamRuntime
    live = NodeLiveOutputStore()
    sink = NodeRuntimeEventSink("g", "n", "agent_node", "", "run", 0, "",
        lambda *a, **k: None, lambda *a: None, update_live_output=live.update, publish_live_event=live.publish_event)
    runtime = AgentStreamRuntime(sink.handle)
    try:
        for index in range(2):
            runtime.on_stream_delta("same", "same")
            assert live.get("g", "n")["text"] == "same"
            persist_assistant_progress(message={"role": "assistant_progress", "content": "same", "context_policy": "exclude"},
                memory_path=str(tmp_path / "memory.md"), messages_path=str(tmp_path / "messages.jsonl"),
                on_committed=runtime.on_assistant_message_committed)
            assert live.get("g", "n")["text"] == ""
        assert len((tmp_path / "messages.jsonl").read_text(encoding="utf-8").splitlines()) == 2
    finally:
        sink.close()


def test_acp_thoughts_and_pre_tool_messages_commit_as_separate_progress_segments(tmp_path):
    from src.harness.acp_events import AcpEvents
    from src.message_protocol import normalize_envelope
    from src.node_storage.node_memory_conversation import read_conversation
    from src.node_storage.node_memory_store import append_node_memory_entry

    memory_path = str(tmp_path / "memory.md")
    messages_path = str(tmp_path / "messages.jsonl")
    append_node_memory_entry(
        memory_path,
        messages_path,
        "user",
        normalize_envelope({"id": "u1", "role": "user", "parts": [{"type": "text", "text": "analyze"}]}, default_role="user"),
    )

    def persist_tool(_g, _n, event):
        append_node_memory_entry(
            memory_path,
            messages_path,
            "tool",
            normalize_envelope(
                {
                    "role": "tool",
                    "parts": [{"type": "tool_call", "call_id": event["call_id"], "name": event["name"], "status": event["status"]}],
                },
                default_role="tool",
            ),
        )

    live = NodeLiveOutputStore()
    sink = NodeRuntimeEventSink(
        "g",
        "n",
        "acp_agent_node",
        str(tmp_path / "config.json"),
        "run",
        0,
        "",
        lambda *args, **kw: None,
        persist_tool,
        update_live_output=live.update,
        update_live_thinking=live.update_thinking,
        publish_live_event=live.publish_event,
        publish_completion_event=live.publish_completion_event,
    )
    context = HarnessContext(str(tmp_path / "config.json"), str(tmp_path), {"task_id": "run"})
    events = HarnessEvents("acp_agent", "acp:native", persisting_event_handler(context, sink.handle))
    parser = AcpEvents(events)
    parser.bind("s")
    try:
        # Round 1: thought followed by two parallel tool calls.
        parser.handle({"sessionId": "s", "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "Round 1 "}}})
        parser.handle({"sessionId": "s", "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "analysis\n\n"}}})
        assert live.get("g", "n")["thinking_text"] == "Round 1 analysis\n\n"

        parser.handle({"sessionId": "s", "update": {"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "read", "status": "in_progress"}})
        assert live.get("g", "n")["thinking_text"] == ""
        assert events.thinking == ""
        parser.handle({"sessionId": "s", "update": {"sessionUpdate": "tool_call", "toolCallId": "t2", "title": "search", "status": "in_progress"}})
        parser.handle({"sessionId": "s", "update": {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "completed", "rawOutput": "ok1"}})
        parser.handle({"sessionId": "s", "update": {"sessionUpdate": "tool_call_update", "toolCallId": "t2", "status": "completed", "rawOutput": "ok2"}})

        # Round 2: fresh thought (must not contain Round 1) followed by tool call.
        parser.handle({"sessionId": "s", "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "Round 2 inspection"}}})
        assert live.get("g", "n")["thinking_text"] == "Round 2 inspection"
        parser.handle({"sessionId": "s", "update": {"sessionUpdate": "tool_call", "toolCallId": "t3", "title": "grep", "status": "in_progress"}})
        assert live.get("g", "n")["thinking_text"] == ""
        parser.handle({"sessionId": "s", "update": {"sessionUpdate": "tool_call_update", "toolCallId": "t3", "status": "completed", "rawOutput": "ok3"}})

        # Mid-run conversation view shows interleaved progress paragraphs and tool segments.
        mid = read_conversation(memory_path, messages_path, running=True)
        assert [m["role"] for m in mid] == ["user", "assistant_progress", "assistant_progress"]
        assert [m["parts"][0]["text"] for m in mid[1:]] == ["Round 1 analysis", "Round 2 inspection"]
        assert mid[1]["parts"][1] == {"type": "meta", "meta": {"kind": "assistant_progress", "context_policy": "exclude"}}
        assert mid[0]["turn_summary"]["progress_segments"] == [
            {"after_message_id": None, "item_count": 0, "tool_count": 0},
            {"after_message_id": mid[1]["id"], "item_count": 2, "tool_count": 2},
            {"after_message_id": mid[2]["id"], "item_count": 1, "tool_count": 1},
        ]

        # Round 3: intermediate agent_message_chunk without messageId before a tool call.
        parser.handle({"sessionId": "s", "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "Round 3 private"}}})
        parser.handle({"sessionId": "s", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Checking one more file."}}})
        parser.handle({"sessionId": "s", "update": {"sessionUpdate": "tool_call", "toolCallId": "t4", "title": "read", "status": "in_progress"}})
        assert live.get("g", "n")["text"] == ""
        assert live.get("g", "n")["thinking_text"] == ""
        parser.handle({"sessionId": "s", "update": {"sessionUpdate": "tool_call_update", "toolCallId": "t4", "status": "completed", "rawOutput": "ok4"}})

        # Final round: identical text to pre-tool progress must still get its own final assistant id.
        parser.handle({"sessionId": "s", "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "Ready to reply"}}})
        parser.handle({"sessionId": "s", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Checking one more file."}}})
        result = parser.finish({"stopReason": "end_turn"})

        records = [json.loads(line) for line in (tmp_path / "messages.jsonl").read_text(encoding="utf-8").splitlines()]
        assert [row["role"] for row in records] == [
            "user",
            "assistant_progress",
            "tool",
            "tool",
            "assistant_progress",
            "tool",
            "assistant_progress",
            "tool",
            "assistant",
        ]
        progress_records = [row for row in records if row["role"] == "assistant_progress"]
        final_record = records[-1]
        assert [row["parts"][0]["text"] for row in progress_records] == [
            "Round 1 analysis",
            "Round 2 inspection",
            "Checking one more file.",
        ]
        assert final_record["parts"][0]["text"] == "Checking one more file."
        assert result.text == "Checking one more file."
        assert result.metadata["assistant_message_id"] == final_record["id"]
        assert result.metadata["assistant_message_id"] not in {row["id"] for row in progress_records}
        assert sink.committed_assistant_ids == {final_record["id"]}
        assert live.get("g", "n")["text"] == ""
        assert live.get("g", "n")["thinking_text"] == ""
    finally:
        sink.close()
