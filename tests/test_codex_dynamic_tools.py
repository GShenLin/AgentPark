"""Tests for Codex dynamic function tools, wire serialization safety, and cancellation."""
from __future__ import annotations

import json
import queue
import threading
import time
from types import SimpleNamespace

import pytest

from nodes.codex_node.runtime.active_turn import run_active_turn
from nodes.codex_node.runtime.app_server_client import CodexAppServerClient, CodexAppServerError
from nodes.codex_node.runtime.dynamic_tools import (
    CodexDynamicTool,
    DynamicToolRegistry,
    GENERIC_TOOL_FAILURE_TEXT,
    MAX_JSON_NESTING_DEPTH,
    sanitize_usv_string,
    serialize_app_server_message,
)
from nodes.codex_node.runtime.server_requests import CodexServerRequestHandlers, ServerRequestRouter
from nodes.codex_node.runtime.session_manager import CodexSessionManager, CodexSessionSpec


def _nested_schema(depth: int) -> dict:
    node: dict = {"type": "string"}
    for _ in range(depth - 1):
        node = {"type": "object", "additionalProperties": node}
    return node


def _lookup_tool(execute, *, description: str = "Look up value", schema: dict | None = None) -> CodexDynamicTool:
    return CodexDynamicTool(
        name="lookup",
        description=description,
        input_schema=schema
        or {
            "type": "object",
            "properties": {"key": {"type": "string"}},
            "required": ["key"],
            "additionalProperties": False,
        },
        execute=execute,
    )


def test_serialize_app_server_message_enforces_depth_and_unicode():
    # Outer dict (1) + params (2) + schema (depth) => total = depth + 2
    ok_payload = {"method": "turn/start", "params": {"outputSchema": _nested_schema(MAX_JSON_NESTING_DEPTH - 2)}}
    encoded = serialize_app_server_message(ok_payload)
    assert encoded.endswith(b"\n")
    assert json.loads(encoded.decode("utf-8"))["method"] == "turn/start"

    too_deep = {"method": "turn/start", "params": {"outputSchema": _nested_schema(MAX_JSON_NESTING_DEPTH - 1)}}
    with pytest.raises(ValueError, match="JSON nesting limit"):
        serialize_app_server_message(too_deep)

    surrogate = "\ud83d"
    with pytest.raises(ValueError, match="Invalid Unicode"):
        serialize_app_server_message({"method": "thread/start", "params": {"description": surrogate}})
    with pytest.raises(ValueError, match="Invalid Unicode"):
        serialize_app_server_message({"method": "thread/start", "params": {surrogate: "x"}})

    valid_emoji = serialize_app_server_message({"method": "thread/start", "params": {"description": "Lookup \U0001f600"}})
    assert json.loads(valid_emoji.decode("utf-8"))["params"]["description"] == "Lookup \U0001f600"


def test_app_server_client_send_wraps_serialization_guard_errors():
    written: list[bytes] = []

    class _FakeStdin:
        def write(self, data: bytes) -> int:
            written.append(data)
            return len(data)

        def flush(self) -> None:
            pass

    client = object.__new__(CodexAppServerClient)
    client._write_lock = threading.Lock()
    client._stderr_lines = []
    client._proc = SimpleNamespace(stdin=_FakeStdin(), poll=lambda: None)

    with pytest.raises(CodexAppServerError, match="JSON nesting limit"):
        client._send({"id": 1, "params": {"schema": _nested_schema(MAX_JSON_NESTING_DEPTH - 1)}})
    with pytest.raises(CodexAppServerError, match="Invalid Unicode"):
        client._send({"id": 2, "params": {"text": "\ud800"}})
    assert written == []


def test_dynamic_tool_registry_validates_schema_isolates_errors_and_sanitizes_output():
    tool = _lookup_tool(lambda args, _ctx: f"val:{args['key']}")
    with pytest.raises(ValueError, match="Duplicate tool name"):
        DynamicToolRegistry([tool, tool])

    first = DynamicToolRegistry([tool])
    registered = first.mark_registered()
    assert first.definitions[0]["type"] == "function"
    assert first.definitions[0]["deferLoading"] is False

    # Same definition with new callback is allowed; changed schema is rejected.
    second = DynamicToolRegistry(
        [_lookup_tool(lambda _a, _c: "updated")],
        registered_definitions=registered,
    )
    assert second.execute_call({"tool": "lookup", "arguments": {"key": "a"}, "callId": "c1"}, threading.Event()) == {
        "success": True,
        "contentItems": [{"type": "inputText", "text": "updated"}],
    }
    with pytest.raises(ValueError, match="Start a new thread"):
        DynamicToolRegistry(
            [_lookup_tool(lambda _a, _c: "x", description="Changed")],
            registered_definitions=registered,
        )

    # Host exceptions and non-string results never leak private details.
    failing = DynamicToolRegistry(
        [
            _lookup_tool(lambda _a, _c: (_ for _ in ()).throw(RuntimeError("secret host token"))),
            CodexDynamicTool(name="bad_return", description="bad", input_schema={"type": "object"}, execute=lambda _a, _c: 123),  # type: ignore[arg-type]
        ]
    )
    err_resp = failing.execute_call({"tool": "lookup", "arguments": {}, "callId": "c2"}, threading.Event())
    assert err_resp == {"success": False, "contentItems": [{"type": "inputText", "text": GENERIC_TOOL_FAILURE_TEXT}]}
    assert "secret" not in json.dumps(err_resp)
    assert failing.execute_call({"tool": "bad_return", "arguments": {}, "callId": "c3"}, threading.Event())["success"] is False
    assert failing.execute_call({"tool": "lookup", "namespace": "mcp", "arguments": {}}, threading.Event())["success"] is False

    # Clipped surrogates in tool output are replaced with U+FFFD so JSON-RPC stays valid.
    clipped = DynamicToolRegistry([_lookup_tool(lambda _a, _c: "\udc00\U0001f600\ud83d")])
    resp = clipped.execute_call({"tool": "lookup", "arguments": {}, "callId": "c4"}, threading.Event())
    assert resp == {"success": True, "contentItems": [{"type": "inputText", "text": "\ufffd\U0001f600\ufffd"}]}
    assert sanitize_usv_string("plain") == "plain"


def test_router_concurrent_out_of_order_replies_scoping_dedup_and_per_call_cancel():
    slow_started = threading.Event()
    slow_cancelled = threading.Event()
    release_fast = threading.Event()

    def execute(args, ctx):
        if ctx.call_id == "slow":
            slow_started.set()
            if ctx.cancel_event.wait(5):
                slow_cancelled.set()
                return "cancelled-should-not-send"
            return "slow-done"
        release_fast.wait(5)
        return f"fast:{args['key']}"

    registry = DynamicToolRegistry([_lookup_tool(execute)])
    router = ServerRequestRouter(CodexServerRequestHandlers(dynamic_tools=registry))
    router.set_active_turn("thr-1", {"turn-1"})

    replies: list[dict] = []
    replies_lock = threading.Lock()

    def on_reply(payload: dict) -> None:
        with replies_lock:
            replies.append(payload)

    # Out-of-turn and wrong-thread requests fail immediately with -32602.
    router.dispatch(
        generation=1, request_id=1, method="item/tool/call",
        params={"threadId": "thr-other", "turnId": "turn-1", "callId": "x1", "tool": "lookup", "arguments": {}},
        on_declined=lambda *_: None, on_reply=on_reply,
    )
    router.dispatch(
        generation=1, request_id=2, method="item/tool/call",
        params={"threadId": "thr-1", "turnId": "turn-other", "callId": "x2", "tool": "lookup", "arguments": {}},
        on_declined=lambda *_: None, on_reply=on_reply,
    )
    assert [r["error"]["code"] for r in replies] == [-32602, -32602]
    replies.clear()

    # Launch slow and fast concurrently; duplicate in-flight callId is rejected.
    w_slow = router.dispatch(
        generation=1, request_id=10, method="item/tool/call",
        params={"threadId": "thr-1", "turnId": "turn-1", "callId": "slow", "tool": "lookup", "arguments": {"key": "s"}},
        on_declined=lambda *_: None, on_reply=on_reply,
    )
    assert slow_started.wait(2)
    router.dispatch(
        generation=1, request_id=11, method="item/tool/call",
        params={"threadId": "thr-1", "turnId": "turn-1", "callId": "slow", "tool": "lookup", "arguments": {"key": "dup"}},
        on_declined=lambda *_: None, on_reply=on_reply,
    )
    assert replies == [{"id": 11, "error": {"code": -32602, "message": "Duplicate tool call ID"}}]
    replies.clear()

    w_fast = router.dispatch(
        generation=1, request_id=12, method="item/tool/call",
        params={"threadId": "thr-1", "turnId": "turn-1", "callId": "fast", "tool": "lookup", "arguments": {"key": "k"}},
        on_declined=lambda *_: None, on_reply=on_reply,
    )
    # Cancel ONLY "slow"; "fast" finishes and sends its reply, "slow" sends nothing.
    assert router.cancel_tool_call("slow") is True
    assert slow_cancelled.wait(2)
    release_fast.set()
    assert w_slow is not None and w_fast is not None
    w_slow.join(2)
    w_fast.join(2)
    assert replies == [
        {"id": 12, "result": {"success": True, "contentItems": [{"type": "inputText", "text": "fast:k"}]}}
    ]


def test_active_turn_cancels_dynamic_tool_on_item_completed_and_turn_exit():
    cancelled_ids: list[str] = []
    cancel_all_calls = []
    scopes: list[tuple[str | None, frozenset[str] | None]] = []

    class _FakeClient:
        def __init__(self) -> None:
            self._notifications: queue.Queue = queue.Queue()

        def request(self, method, _params, **_kwargs):
            assert method == "turn/start"
            self._notifications.put(
                {"method": "item/completed", "params": {"threadId": "thr-1", "turnId": "turn-1", "item": {"type": "dynamicToolCall", "id": "call-7"}}}
            )
            self._notifications.put(
                {"method": "item/completed", "params": {"threadId": "thr-1", "turnId": "turn-1", "item": {"type": "agentMessage", "id": "m1", "text": "ok"}}}
            )
            self._notifications.put(
                {"method": "turn/completed", "params": {"threadId": "thr-1", "turnId": "turn-1", "turn": {"id": "turn-1", "status": "completed"}}}
            )
            return {"turn": {"id": "turn-1"}}

        def _raise_if_exited(self) -> None:
            pass

        def set_active_turn(self, thread_id, turn_ids) -> None:
            scopes.append((thread_id, frozenset(turn_ids) if turn_ids is not None else None))

        def clear_active_turn(self) -> None:
            scopes.append((None, None))

        def cancel_dynamic_tool_call(self, call_id: str) -> None:
            cancelled_ids.append(call_id)

        def cancel_all_dynamic_tool_calls(self) -> None:
            cancel_all_calls.append(True)

    answer = run_active_turn(
        _FakeClient(), "thr-1", "hi", error_type=CodexAppServerError,
        event_handler=None, cancel_source=None, consume_user_inputs=None,
    )
    assert answer == "ok"
    assert cancelled_ids == ["call-7"]
    assert len(cancel_all_calls) >= 1
    assert scopes[0] == ("thr-1", None)
    assert ("thr-1", frozenset({"turn-1"})) in scopes
    assert scopes[-1] == (None, None)


def test_session_manager_enforces_dynamic_tool_catalog_and_per_turn_callbacks(tmp_path):
    started_calls: list[dict] = []
    bound_handlers: list[CodexServerRequestHandlers | None] = []

    class _FakeLease:
        base_url = "http://127.0.0.1:9999"
        token = "tok"

    class _FakeGateway:
        def register(self, _pid, *, model=""):
            return _FakeLease()

        def release(self, _tok):
            pass

        def observe_requests(self, _tok, _cb):
            from contextlib import nullcontext
            return nullcontext()

    class _FakeClient:
        def __init__(self, _cmd: str) -> None:
            self.handlers: CodexServerRequestHandlers | None = None
            self.alive = True

        def is_alive(self) -> bool:
            return self.alive

        def close(self) -> None:
            self.alive = False

        def set_server_request_handlers(self, handlers) -> None:
            self.handlers = handlers
            bound_handlers.append(handlers)

        def request(self, method, _params, **_kwargs):
            if method == "model/list":
                return {"data": [{"id": "gpt-5.4", "model": "gpt-5.4", "isDefault": True}], "nextCursor": None}
            raise AssertionError(method)

        def start_thread_with_result(self, **kwargs):
            started_calls.append(dict(kwargs))
            return SimpleNamespace(thread_id="thr-dyn-1", thread={"id": "thr-dyn-1", "turns": []})

        def run_turn(self, _thread_id, _text, **_kwargs):
            assert self.handlers is not None and self.handlers.dynamic_tools is not None
            resp = self.handlers.dynamic_tools.execute_call(
                {"tool": "lookup", "arguments": {"key": "k"}, "callId": "c1"}, threading.Event()
            )
            return resp["contentItems"][0]["text"]

    mgr = CodexSessionManager(gateway=_FakeGateway(), client_factory=_FakeClient)
    spec = CodexSessionSpec(
        session_key="s1", provider_id="openai", model="gpt-5.4", command="codex",
        cwd=str(tmp_path), sandbox="read-only", state_path=str(tmp_path / "state.json"),
    )

    # Turn 1 registers dynamicTools on thread/start and runs turn-1 callback.
    r1 = mgr.run_turn(spec, "turn 1", dynamic_tools=[_lookup_tool(lambda _a, _c: "first-callback")])
    assert r1 == "first-callback"
    assert len(started_calls) == 1
    assert started_calls[0]["dynamic_tools"][0]["name"] == "lookup"

    # Turn 2 with updated callback runs ONLY the turn-2 callback.
    r2 = mgr.run_turn(spec, "turn 2", dynamic_tools=[_lookup_tool(lambda _a, _c: "second-callback")])
    assert r2 == "second-callback"

    # Turn 3 omitting dynamic_tools must NOT reuse turn-2 callback -> generic failure.
    r3 = mgr.run_turn(spec, "turn 3")
    assert r3 == GENERIC_TOOL_FAILURE_TEXT

    # Turn 4 attempting to alter the tool schema fails fast before running.
    with pytest.raises(ValueError, match="Start a new thread"):
        mgr.run_turn(spec, "turn 4", dynamic_tools=[_lookup_tool(lambda _a, _c: "x", description="mutated")])

    # Handlers are always cleared after each turn.
    assert bound_handlers[-1] is None
    mgr.close_all()
