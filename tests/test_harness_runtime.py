from __future__ import annotations

import json
import sys
import threading
import time

import pytest

from src.harness.acp_events import AcpEvents
from src.harness.adapters.pi import PiEvents
from src.harness.adapters.openclaw import parse_result
from src.harness.events import HarnessEvents
from src.harness.process import run_process
from src.runtime_cancellation import CancellationRequested


def test_pi_native_events_project_tools_and_reject_failed_assistant():
    emitted = []
    events = HarnessEvents("pi", "p", emitted.append)
    parser = PiEvents(events)
    for event in [
        {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "Hello"}},
        {"type": "tool_execution_start", "toolCallId": "call1", "toolName": "read", "args": {"path": "x"}},
        {"type": "tool_execution_end", "toolCallId": "call1", "toolName": "read", "result": {"text": "data"}},
        {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Done"}]}},
    ]:
        parser.handle(json.dumps(event))
    assert parser.final_text == "Done"
    result = events.done(parser.final_text)
    assert [item["type"] for item in emitted] == ["node_message_delta", "tool_call_start", "tool_call_end", "node_assistant_message_committed", "node_message_done"]
    assert result.metadata["response_metadata"]["runtime_tool_calls"][0]["name"] == "read"
    with pytest.raises(RuntimeError, match="Pi failed"):
        parser.handle(json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "error", "errorMessage": "upstream failed"}}))


def test_deepseek_acp_validates_session_and_text_contract():
    events = HarnessEvents("deepseek_harness", "p", None)
    parser = AcpEvents(events)
    parser.handle({"sessionId": "session-123", "update": {"sessionUpdate": "config_option_update"}})
    parser.bind("session-123")
    parser.handle({"sessionId": "session-123", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "hello"}}})
    assert events.text == "hello"
    with pytest.raises(ValueError, match="different session"):
        parser.handle({"sessionId": "other", "update": {}})
    with pytest.raises(ValueError, match="ACP image block requires mimeType"):
        parser.handle({"sessionId": "session-123", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "image"}}})


def test_deepseek_cannot_end_with_an_unfinished_tool():
    from src.harness.adapters.deepseek_harness import Adapter
    from types import SimpleNamespace
    events = HarnessEvents("deepseek_harness", "p", None)
    adapter = Adapter()
    adapter.session_id = "session"
    class Client:
        def request(self, method, params):
            self.on_update({"sessionId": "session", "update": {"sessionUpdate": "tool_call",
                "toolCallId": "pending", "title": "research", "rawInput": {}}})
            return {"stopReason": "end_turn"}
    adapter.client = Client()
    with pytest.raises(ValueError, match="unfinished tool"):
        adapter.turn("explore", SimpleNamespace(instruction="", consume_user_inputs=None), events)


def test_acp_message_ids_keep_progress_separate_from_final_summary():
    captured = []
    parser = AcpEvents(HarnessEvents("deepseek_harness", "p", captured.append))
    parser.bind("parent")
    for ident, text in [("first", "waiting"), ("second", "final "), ("second", "summary")]:
        parser.handle({"sessionId": "parent", "update": {"sessionUpdate": "agent_message_chunk",
            "messageId": ident, "content": {"type": "text", "text": text}}})
    assert parser.finish({"stopReason": "end_turn"}).text == "final summary"
    assert captured[0]["text"] == "waiting"
    assert captured[-1]["text"] == "final summary"



def test_openclaw_accepts_only_payload_contract():
    assert parse_result({"payloads":[{"text":"hello"},{"text":"world"}]}) == "hello\nworld"
    with pytest.raises(ValueError):
        parse_result({"result":"unstructured"})
    with pytest.raises(RuntimeError):
        parse_result({"payloads":[]})


def test_process_reads_utf8_stdin_and_surfaces_exit_error(tmp_path):
    assert run_process([sys.executable, "-c", "import sys; print(sys.stdin.read())"], cwd=str(tmp_path),
                       stdin="中文\nline", env={**__import__('os').environ, "PYTHONIOENCODING": "utf-8"}).strip() == "中文\nline"
    with pytest.raises(RuntimeError, match="specific failure"):
        run_process([sys.executable, "-c", "import sys; sys.stderr.write('specific failure'); sys.exit(4)"], cwd=str(tmp_path))


def test_process_cancellation_and_timeout(tmp_path):
    cancel = threading.Event()
    timer = threading.Timer(0.25, cancel.set)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(CancellationRequested):
            run_process([sys.executable, "-c", "import time; time.sleep(30)"], cwd=str(tmp_path), cancel_source=cancel)
    finally:
        timer.cancel()
    assert time.monotonic() - started < 5
    with pytest.raises(TimeoutError):
        run_process([sys.executable, "-c", "import time; time.sleep(30)"], cwd=str(tmp_path), timeout=0.2)
