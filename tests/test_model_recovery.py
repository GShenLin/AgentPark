import json
import threading
import time
from types import SimpleNamespace

import pytest

from src.agent_step_ledger import AgentStepLedger
from src.cli_provider_runtime.chat_wire import responses_sse_to_chat
from src.node_storage.runtime_notice import normalize_runtime_notice
from src.providers.curl_transport import CurlHttpTransport, CurlResponse
from src.providers.model_recovery import MODEL_RETRY_STAGE, is_model_unavailable
from src.providers.openai_transport_errors import OpenAIHttpError
from src.runtime_cancellation import CancellationRequested, CancellationSignal
from tests.test_claude_agent import _build_agent as _claude
from tests.test_node_runtime_event_sink import _build_sink
from tests.test_openai_chat_runtime import _build_openai_chat_agent
from tests.test_provider_runtime_events import _build_gemini_agent


def _delta(**fields):
    return json.dumps({"choices": [{"delta": fields}]})


def _gateway_overload():
    frames = [
        {"type": "response.created", "response": {"id": "resp_test"}},
        {"type": "response.failed", "response": {"error": {
            "code": "server_is_overloaded", "type": "service_unavailable_error",
            "message": "Our servers are currently overloaded. Please try again later.",
        }}},
    ]
    wire = [f"data: {json.dumps(frame)}\n\n".encode() for frame in frames]
    for frame in responses_sse_to_chat(wire, model="test"):
        yield frame.decode().removeprefix("data: ").strip()


def test_gateway_overload_keeps_tool_result_and_resumes_one_request(tmp_path, monkeypatch):
    agent = _build_openai_chat_agent()
    ledger = AgentStepLedger(str(tmp_path / "steps.jsonl"))
    agent._agent_step_ledger = lambda: ledger
    agent._write_sse_debug_if_needed = lambda **kwargs: None
    calls, payloads, waits, events = [], [], [], []
    agent.tool_event_callback = events.append

    def save_once():
        calls.append(1)
        return "saved-114"

    agent.tools.function_map["save_once"] = save_once
    tool = {"id": "call_1", "index": 0, "type": "function",
            "function": {"name": "save_once", "arguments": "{}"}}

    def stream(**kwargs):
        payloads.append(kwargs["payload_json"])
        if len(payloads) == 1:
            yield _delta(content="Saving", tool_calls=[tool])
        elif len(payloads) <= 9:
            yield from _gateway_overload()
            return
        else:
            yield _delta(content="Finished")
        yield "[DONE]"

    agent._curl_post_sse_data_lines = stream
    monkeypatch.setattr("src.providers.model_recovery.sleep_with_cancel", lambda delay, _: waits.append(delay))
    assert agent.Send(stream=True) == "Finished"
    assert waits == [5] * 8
    assert calls == [1] and len(payloads) == 10 and len(set(payloads[1:])) == 1
    context = json.loads(payloads[-1])["messages"]
    assert [(m["tool_call_id"], m["content"]) for m in context if m["role"] == "tool"] == [
        ("call_1", "saved-114")
    ]
    notices = [normalize_runtime_notice(e) for e in events if e.get("stage") == MODEL_RETRY_STAGE]
    assert [e["retry"]["attempt"] for e in notices] == list(range(1, 9))
    assert all(e["retry"]["max_retries"] is None and e["retry"]["reason"] == "model_unavailable"
               for e in notices)
    assert len([e for e in events if e.get("stage") == "provider_request_completed"]) == 2
    records = ledger.read()
    scheduled = [r for r in records if r["event"] == "provider_retry_scheduled"]
    assert len(scheduled) == 8 and len({r["request_id"] for r in scheduled}) == 1
    assert all(r["max_retries"] is None for r in scheduled)
    assert not any(r["event"] == "provider_request_failed" for r in records)


@pytest.mark.parametrize("stream", [False, True])
def test_unlimited_503_uses_fixed_delay_and_replaces_live_status(stream, tmp_path, monkeypatch):
    agent = _build_openai_chat_agent()
    sink, *_ = _build_sink(tmp_path)
    blocks, removed, requests = [], [], []
    sink.update_live_activity = lambda g, n, b, **kw: blocks.append(b)
    sink.remove_live_activity = lambda g, n, key, **kw: removed.append(key)
    sink.handle({"type": "node_response_started", "input_message_ids": ["user-1"]})
    agent.tool_event_callback = sink.handle
    agent.config.update(retryDelaySec=37, maxRetries=0)
    agent._write_sse_debug_if_needed = lambda **kwargs: None

    def send(**kwargs):
        requests.append(kwargs["payload_json"])
        if len(requests) <= 3:
            raise OpenAIHttpError(503, '{"error":{"message":"busy test-key"}}',
                                  headers={"Retry-After": "120", "X-Should-Retry": "false"})
        if stream:
            return iter([_delta(content="ok"), "[DONE]"])
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

    def wait(delay, source):
        assert delay == 5
        details = blocks[-1]["details"]
        assert details["attempt"] == len(requests) and details["max_retries"] is None
        assert details["reason"] == "model_unavailable"
        assert "503" in details["error"] and "test-key" not in details["error"]
        assert 0 < details["retry_at_ms"] - time.time_ns() // 1_000_000 <= 5000

    monkeypatch.setattr("src.providers.model_recovery.sleep_with_cancel", wait)
    agent._curl_post_sse_data_lines = agent._curl_post_json_once = send
    assert agent.Send(stream=stream) == "ok"
    assert len(requests) == 4 and len(set(requests)) == 1
    assert len(blocks) == 3 and {b["response_id"] for b in blocks} == {"user-1"}
    assert removed == ["network_retry:current"]


def test_cancel_during_wait_sends_no_more_requests():
    agent = _build_openai_chat_agent()
    agent.cancel_event = CancellationSignal()
    requests, notices = [], []
    timer = threading.Timer(0.08, agent.cancel_event.set)

    def stream(**kwargs):
        requests.append(1)
        return iter([_delta(role="assistant"), '{"error":{"status":503,"message":"unavailable"}}', "[DONE]"])

    def observe(event):
        if event.get("stage") == MODEL_RETRY_STAGE:
            notices.append(event)
            timer.start()

    agent._curl_post_sse_data_lines = stream
    agent.tool_event_callback = observe
    try:
        started = time.monotonic()
        with pytest.raises(CancellationRequested):
            agent.Send(stream=True)
        assert time.monotonic() - started < 3
        assert len(notices) == len(requests) == 1
    finally:
        timer.cancel()


def test_finite_retry_budget_is_independent_of_model_recovery(monkeypatch):
    agent = _build_openai_chat_agent()
    agent.config.update(maxRetries=1, retryDelaySec=2)
    errors = iter([503, 429, 503, 429])
    delays = []

    def post(**kwargs):
        raise OpenAIHttpError(next(errors), "busy")

    def wait(delay, source):
        delays.append(delay)

    agent._curl_post_json_once = post
    monkeypatch.setattr("src.providers.model_recovery.sleep_with_cancel", wait)
    monkeypatch.setattr("src.providers.openai_chat_transport.sleep_with_cancel", wait)
    with pytest.raises(RuntimeError, match="HTTP 429"):
        agent.Send(stream=False)
    assert delays == [5, 2, 5]


@pytest.mark.parametrize("code", ["insufficient_quota", "slow_down", "context_length_exceeded", "invalid_prompt"])
def test_terminal_and_rate_limit_codes_do_not_become_unlimited(code):
    assert not is_model_unavailable(OpenAIHttpError(503, "error", provider_code=code))
    assert not is_model_unavailable(OpenAIHttpError(429, "busy", provider_code="server_is_overloaded"))


def test_unclassified_stream_error_never_commits_an_empty_response():
    agent = _build_openai_chat_agent()
    agent._curl_post_sse_data_lines = lambda **kw: iter([
        _delta(role="assistant"), '{"error":{"message":"upstream failure","type":"agentpark_gateway_error"}}',
        "[DONE]",
    ])
    with pytest.raises(RuntimeError, match="upstream failure"):
        agent.Send(stream=True)
    assert [m["role"] for m in agent.messages] == ["user"]


def test_partial_overloaded_stream_does_not_commit_text_or_dispatch_tools(monkeypatch):
    agent = _build_openai_chat_agent()
    calls, text, thoughts = [], [], []
    agent.tools.function_map["save_once"] = lambda: calls.append(1)
    tool = {"id": "partial", "index": 0, "type": "function",
            "function": {"name": "save_once", "arguments": "{}"}}
    responses = iter([
        [_delta(content="Draft", reasoning_content="Thinking", tool_calls=[tool]),
         '{"error":{"code":"server_is_overloaded"}}', "[DONE]"],
        [_delta(content="Final"), "[DONE]"],
    ])
    agent._curl_post_sse_data_lines = lambda **kw: iter(next(responses))
    monkeypatch.setattr("src.providers.model_recovery.sleep_with_cancel", lambda *_: None)
    assert agent.Send(stream=True, stream_handler=lambda d, full: text.append(full),
                      thinking_stream_handler=lambda d, full, p: thoughts.append(full)) == "Final"
    assert not calls and text == ["Draft", "", "Final"] and thoughts == ["Thinking", ""]
    assert [m["content"] for m in agent.messages] == ["hello", "Final"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("provider", ["claude", "gemini"])
def test_native_chat_recovers_http_and_stream_failures(monkeypatch, stream, provider):
    waits, bodies, notices = [], [], []
    monkeypatch.setattr("src.providers.model_recovery.sleep_with_cancel", lambda delay, _: waits.append(delay))
    agent = _claude() if provider == "claude" else _build_gemini_agent()
    agent.config["maxRetries"] = 0
    agent.tool_event_callback = notices.append
    agent._write_sse_debug_if_needed = lambda **kw: None
    success = ('{"content":[{"type":"text","text":"ok"}]}' if provider == "claude"
               else '{"candidates":[{"content":{"parts":[{"text":"ok"}]}}]}')

    def post(*args, **kw):
        bodies.append(kw.get("body") or kw["payload_json"])
        return CurlResponse("busy", 503) if len(bodies) == 1 else CurlResponse(success, 200)

    def lines(*args, **kw):
        bodies.append(kw["payload_json"])
        if len(bodies) == 1:
            yield CurlResponse("busy", 503)
        elif len(bodies) == 2:
            yield '{"type":"error","error":{"code":503,"message":"busy"}}'
        elif provider == "claude":
            yield '{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}'
            yield '{"type":"message_stop"}'
        else:
            yield success

    if provider == "claude":
        agent._curl_post_once_raw = post
        agent._curl_post_sse_raw_lines = lines
    else:
        agent._read_provider_config_from_file = lambda: dict(agent.config)
        agent._get_messages_with_memory = lambda: [{"role": "user", "content": "test"}]
        agent.Message = lambda *args, **kwargs: None
        agent.tools = SimpleNamespace(tool_declarations=[])
        agent.save_inline_images = lambda *args, **kwargs: []
        monkeypatch.setattr(CurlHttpTransport, "request", post)
        monkeypatch.setattr(CurlHttpTransport, "stream_sse_data", lines)
    assert agent.Send(stream=stream, stream_handler=lambda *_: None) == "ok"
    assert waits == ([5, 5] if stream else [5])
    assert len(set(bodies)) == 1 and len(bodies) == len(waits) + 1
    assert len([e for e in notices if e.get("stage") == MODEL_RETRY_STAGE]) == len(waits)


@pytest.mark.parametrize("extra", [{"max_retries": None}, {"reason": "model_unavailable"},
                                    {"reason": "model_unavailable", "max_retries": 1}])
def test_unlimited_notice_requires_explicit_mode_and_null_limit(extra):
    with pytest.raises(ValueError, match="max_retries"):
        normalize_runtime_notice({"type": "runtime_notice", "message": "wait", "retry": {
            "error": "HTTP 503", "attempt": 1, "retry_at_ms": 5000, **extra,
        }})
