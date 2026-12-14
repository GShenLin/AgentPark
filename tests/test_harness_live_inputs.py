"""Busy-input contracts across native Harness protocols, with deterministic peers."""
import asyncio
import json
import queue
from collections import deque
from types import SimpleNamespace

import pytest
from claude_agent_sdk import ResultMessage

from nodes.claude_node.runtime.active_turn import run_active_turn as run_claude
from nodes.codex_node.runtime.active_turn import run_active_turn as run_codex
from nodes.codex_node.runtime.app_server_client import CodexAppServerError
from src.harness.events import HarnessEvents
from src.harness.user_inputs import take_user_inputs


@pytest.mark.parametrize("harness", ["deepseek_harness", "minimax_code", "opencode"])
def test_acp_adapters_cancel_and_confirm_before_prompting(harness):
    from importlib import import_module
    adapter = import_module("src.harness.adapters." + harness).Adapter()
    adapter.session_id = "session"
    actions, queries = [], []
    batches = iter([["correction"], [], [], []])
    class Client:
        def notify(self, method, params):
            actions.append(method)
            assert len(queries) == 1
        def request(self, method, params, *, on_poll):
            queries.append(params)
            actions.append(method)
            if len(queries) == 1:
                self.on_update({"sessionId": "session", "update": {"sessionUpdate": "tool_call",
                    "toolCallId": "old-tool", "title": "work", "rawInput": {}}})
                on_poll()
                assert actions == ["session/prompt", "session/cancel"]
                actions.append("cancel confirmed")
                return {"stopReason": "cancelled"}
            assert actions[-2] == "cancel confirmed"
            assert params["prompt"][0]["text"] == "correction"
            self.on_update({"sessionId": "session", "update": {"sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "corrected"}}})
            return {"stopReason": "end_turn"}
    adapter.client = Client()
    events = HarnessEvents(harness, "p", None)
    request = SimpleNamespace(instruction="", consume_user_inputs=lambda: next(batches))
    assert adapter.turn("start", request, events).text == "corrected"
    assert not events.started
    assert events.tools["old-tool"]["status"] == "failed"


@pytest.mark.parametrize("disposition", ["queued", "started"])
def test_pi_waits_for_additional_prompt_ack_and_actual_settlement(disposition):
    from src.harness.adapters.pi import Adapter
    frames, prompts = deque(), []
    def response(ident, value):
        return {"type": "response", "id": ident, "command": "prompt", "success": True, "data": {"disposition": value}}
    def answer(text):
        return {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": text}]}}
    class Client:
        def send(self, frame):
            prompts.append(frame)
            if len(prompts) == 1:
                frames.append(response(frame["id"], "started"))
                if disposition == "started":
                    frames.extend([answer("old"), {"type": "agent_settled", "aborted": False}])
            else:
                assert frame["streamingBehavior"] == "steer"
                frames.extend([response(frame["id"], disposition), answer("corrected"),
                               {"type": "agent_settled", "aborted": False}])
        def receive(self, *, on_poll):
            on_poll()
            return frames.popleft()
    batches = iter([[], ["correction"]])
    adapter = Adapter()
    adapter.client = Client()
    request = SimpleNamespace(consume_user_inputs=lambda: next(batches, []))
    assert adapter.turn("start", request, HarnessEvents("pi", "p", None)).text == "corrected"
    assert len(prompts) == 2 and not frames


@pytest.mark.parametrize("settled_race", [False, True])
def test_codex_steers_exact_active_turn_and_recovers_verified_settlement(settled_race):
    actions = []
    class Client:
        def __init__(self):
            self._notifications = queue.Queue()
            self.started = 0
        def _raise_if_exited(self):
            pass
        def read_thread(self, ident):
            assert settled_race
            return {"turns": [{"id": "root", "status": "completed"}]}
        def complete(self, ident):
            self._notifications.put({"method": "item/agentMessage/delta", "params": {"threadId": "thread", "turnId": ident, "delta": "corrected"}})
            self._notifications.put({"method": "turn/completed", "params": {"threadId": "thread", "turn": {"id": ident, "status": "completed"}}})
        def request(self, method, params, **kwargs):
            actions.append((method, params))
            if method == "turn/start":
                self.started += 1
                ident = "root" if self.started == 1 else "follow"
                if settled_race or self.started > 1:
                    self.complete(ident)
                return {"turn": {"id": ident}}
            assert params["expectedTurnId"] == "root"
            if settled_race:
                raise CodexAppServerError("already ended", rpc_error={"code": -32600})
            self.complete("root")
            return {"turnId": "root"}
    batches = iter([["correction"]])
    client = Client()
    assert run_codex(client, "thread", "start", error_type=CodexAppServerError,
        event_handler=None, cancel_source=None, consume_user_inputs=lambda: next(batches, [])) == "corrected"
    assert client.started == (2 if settled_race else 1)
    assert actions[1][0] == "turn/steer"


@pytest.mark.parametrize("terminal_reason", [None, "aborted_streaming", "aborted_tools"])
def test_claude_interrupts_busy_sdk_and_waits_for_old_result_before_new_query(terminal_reason):
    actions = []
    def result(text):
        return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
            is_error=False, num_turns=1, session_id="session", result=text)
    class Client:
        def __init__(self):
            self.messages = asyncio.Queue()
        async def query(self, text):
            actions.append(text)
            if text == "correction":
                assert actions == ["start", "interrupt", "old result", "correction"]
                await self.messages.put(result("corrected"))
        async def interrupt(self):
            actions.append("interrupt")
            message = result("interrupted")
            message.terminal_reason = terminal_reason
            message.is_error = terminal_reason is not None
            await self.messages.put(message)
        async def receive_messages(self):
            while True:
                message = await self.messages.get()
                if message.result == "interrupted":
                    actions.append("old result")
                yield message
    batches = iter([["correction"]])
    async def run():
        session = SimpleNamespace(client=Client(), session_id="session")
        return await run_claude(session, "start",
                               consume_user_inputs=lambda: next(batches, []))
    assert asyncio.run(run()) == "corrected"


@pytest.mark.parametrize("value", ["text", {}, [""], [None]])
def test_live_input_consumer_rejects_unstructured_returns(value):
    with pytest.raises(TypeError, match="list of non-empty"):
        take_user_inputs(lambda: value)


def test_every_harness_declares_busy_input_policy():
    from src.harness.registry import DESCRIPTORS
    from src.node_storage.node_message_delivery import IMMEDIATE_MODES
    from src.web_backend.node_metadata_reader import load_node_instance
    for descriptor in DESCRIPTORS:
        node = load_node_instance(descriptor.node_type)
        expected_live = descriptor.id != "antigravity"
        assert node.live_user_input is expected_live
        assert (descriptor.node_type in IMMEDIATE_MODES) is expected_live


def test_acp_cancelled_turn_commits_partial_progress_resets_stream_and_keeps_attachments(tmp_path):
    import base64
    from src.harness.acp_turn import run_acp_turn

    img = tmp_path / "follow.png"
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    img.write_bytes(png_bytes)

    emitted = []
    events = HarnessEvents("acp_agent", "acp:native", emitted.append)
    seen_prompts = []
    cancelled_notifications = []
    envelopes = iter([[
        {
            "role": "user",
            "parts": [
                {"type": "text", "text": "inspect this image instead"},
                {"type": "resource", "resource": {"uri": str(img), "kind": "image", "mime": "image/png", "name": "follow.png"}},
            ],
        }
    ], [], []])

    class FakeClient:
        def __init__(self):
            self.on_update = None

        def notify(self, method, params):
            cancelled_notifications.append((method, params))

        def request(self, method, params, *, on_poll=None):
            seen_prompts.append(params["prompt"])
            if len(seen_prompts) == 1:
                self.on_update({
                    "sessionId": "s1",
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "partial first reply"}},
                })
                self.on_update({"sessionId": "s1", "update": {
                    "sessionUpdate": "tool_call", "toolCallId": "command", "title": "Run command", "status": "in_progress",
                }})
                assert on_poll() is True
                self.on_update({"sessionId": "s1", "update": {
                    "sessionUpdate": "tool_call_update", "toolCallId": "command", "status": "failed",
                }})
                return {"stopReason": "cancelled"}
            self.on_update({"sessionId": "s1", "update": {
                "sessionUpdate": "tool_call_update", "toolCallId": "command", "status": "failed", "rawOutput": "command interrupted",
            }})
            self.on_update({
                "sessionId": "s1",
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "fresh second reply"}},
            })
            return {"stopReason": "end_turn"}

    req = SimpleNamespace(instruction="", consume_user_envelopes=lambda: next(envelopes, []))
    result = run_acp_turn(
        FakeClient(),
        "s1",
        "start",
        req,
        events,
        prompt_capabilities={"image": True},
    )
    assert cancelled_notifications == [("session/cancel", {"sessionId": "s1"})]
    assert result.text == "fresh second reply"
    assert [e["call_id"] for e in emitted if e.get("type") == "tool_call_end"] == ["command"]
    call, = result.metadata["response_metadata"]["runtime_tool_calls"]
    assert call["error"] == "command interrupted"
    # Second turn's delta must not concatenate onto the cancelled turn's partial text.
    deltas = [e for e in emitted if e.get("type") == "node_message_delta"]
    assert deltas[-1]["text"] == "fresh second reply"
    committed_progress = [e for e in emitted if e.get("type") == "node_assistant_message_committed" and e.get("role") == "assistant_progress"]
    assert committed_progress and committed_progress[0]["text"] == "partial first reply"
    # Follow-up prompt preserves the image attachment block.
    assert seen_prompts[1][0]["type"] == "text"
    assert "inspect this image instead" in seen_prompts[1][0]["text"]
    assert seen_prompts[1][1]["type"] == "image"
    assert base64.b64decode(seen_prompts[1][1]["data"]) == png_bytes


def test_acp_interrupts_during_host_terminal_wait_for_exit(tmp_path):
    import os
    import sys
    import threading
    import time
    from src.harness.acp_client import AcpClient
    from src.harness.acp_host import AcpHostCapabilities
    from src.harness.acp_turn import run_acp_turn

    source = """import sys, json
first = json.loads(input())
print(json.dumps({"jsonrpc":"2.0","id":"tc","method":"terminal/create","params":{"command":sys.executable,"args":["-c","import time; time.sleep(30)"]}}), flush=True)
tid = json.loads(input())["result"]["terminalId"]
print(json.dumps({"jsonrpc":"2.0","id":"tw","method":"terminal/wait_for_exit","params":{"terminalId":tid}}), flush=True)
# Client sends session/cancel notification before/around wait_for_exit completion; read until we see both response and cancel.
got_cancel = False
got_wait = False
while not (got_cancel and got_wait):
    msg = json.loads(input())
    if msg.get("method") == "session/cancel":
        got_cancel = True
    elif msg.get("id") == "tw":
        got_wait = True
print(json.dumps({"jsonrpc":"2.0","id":first["id"],"result":{"stopReason":"cancelled"}}), flush=True)
second = json.loads(input())
text = second["params"]["prompt"][0]["text"]
print(json.dumps({"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"s1","update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"handled:" + text}}}}), flush=True)
print(json.dumps({"jsonrpc":"2.0","id":second["id"],"result":{"stopReason":"end_turn"}}), flush=True)
"""
    host = AcpHostCapabilities(tmp_path)
    client = AcpClient(
        [sys.executable, "-u", "-c", source],
        cwd=str(tmp_path),
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        on_update=lambda _: None,
        on_client_request=host.handle_request,
        on_close=host.close,
    )
    ready_input = threading.Event()
    consumed = False

    def consume():
        nonlocal consumed
        if ready_input.is_set() and not consumed:
            consumed = True
            return ["stop waiting"]
        return []

    timer = threading.Timer(0.25, ready_input.set)
    timer.start()
    started = time.monotonic()
    try:
        events = HarnessEvents("acp_agent", "acp:native", None)
        req = SimpleNamespace(instruction="", consume_user_inputs=consume)
        result = run_acp_turn(client, "s1", "run slow cmd", req, events, host=host)
    finally:
        timer.cancel()
        client.close()
    elapsed = time.monotonic() - started
    assert result.text == "handled:stop waiting"
    assert elapsed < 5.0


def test_claude_busy_input_during_background_wait_needs_no_second_parent_result():
    from claude_agent_sdk import SystemMessage
    progress = False
    submitted = False
    queries = []
    def result(text):
        return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                             num_turns=1, session_id="session", result=text)
    class Client:
        async def query(self, text):
            queries.append(text)
        async def interrupt(self):
            raise AssertionError("Idle parent must not wait for an interrupt result")
        async def receive_messages(self):
            yield SystemMessage(subtype="task_started", data={"task_id": "child"})
            yield result("working")
            yield SystemMessage(subtype="task_progress", data={"task_id": "child"})
            assert queries == ["start", "correction"]
            yield SystemMessage(subtype="task_notification", data={"task_id": "child", "status": "completed"})
            yield result("corrected")
    def handle(message):
        nonlocal progress
        if isinstance(message, SystemMessage) and message.subtype == "task_progress":
            progress = True
    def consume():
        nonlocal submitted
        if progress and not submitted:
            submitted = True
            return ["correction"]
        return []
    session = SimpleNamespace(client=Client(), session_id="session")
    assert asyncio.run(run_claude(session, "start", event_handler=handle, consume_user_inputs=consume)) == "corrected"


def test_claude_cancelled_tool_projection_finishes_before_corrected_answer():
    from claude_agent_sdk import AssistantMessage, ToolUseBlock
    from nodes.claude_node.runtime.live_bridge import ClaudeLiveBridge
    events = []
    bridge = ClaudeLiveBridge(events.append)
    bridge.handle(AssistantMessage(content=[ToolUseBlock(id="tool", name="Bash", input={})], model="test"))
    bridge.handle(ResultMessage(subtype="error_during_execution", duration_ms=1, duration_api_ms=1,
        is_error=True, num_turns=1, session_id="session", terminal_reason="aborted_tools"))
    assert [e["type"] for e in events if e["type"].startswith("tool_call_")] == ["tool_call_start", "tool_call_end"]
    assert not bridge._tool_started_at
