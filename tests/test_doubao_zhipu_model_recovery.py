import json
from threading import Event

import pytest

from src.providers.curl_transport import CurlResponse
from src.runtime_cancellation import CancellationRequested
from tests.test_doubao_stream_tool_call_markers import _build_agent
from tests.test_responses_tool_recovery import call_event, completed_event
from tests.test_zhipu_agent import _make_zhipu_agent


def _agent(name):
    agent = _build_agent() if name == "doubao" else _make_zhipu_agent()
    agent.config.update(responsesApi=False, maxRetries=0)
    agent.messages = [{"role": "user", "content": "hello"}]
    agent.events = []
    agent.tool_event_callback = agent.events.append
    return agent


@pytest.mark.parametrize("name", ["doubao", "zhipu"])
@pytest.mark.parametrize("stream", [False, True])
def test_chat_retries_http_and_embedded_503_without_changing_payload(monkeypatch, name, stream):
    agent = _agent(name)
    waits, payloads = [], []
    monkeypatch.setattr("src.providers.model_recovery.sleep_with_cancel", lambda delay, _: waits.append(delay))
    failure = {"error": {"code": "server_is_overloaded", "message": "busy"}}
    failures = [CurlResponse("busy", 503), failure, {"error": {"status": 503, "message": "busy"}}]

    def post(**kwargs):
        payloads.append(kwargs["payload_json"])
        result = failures.pop(0) if failures else {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
        return result if isinstance(result, CurlResponse) else CurlResponse(json.dumps(result), 200)

    def sse(**kwargs):
        payloads.append(kwargs["payload_json"])
        result = failures.pop(0) if failures else {"choices": [{"delta": {"content": "ok"}}]}
        yield result if isinstance(result, CurlResponse) else json.dumps(result)
        yield "[DONE]"

    agent._curl_post_once_raw = post
    agent._curl_post_sse_raw_lines = sse
    assert agent.Send(run_tools=False, stream=stream) == "ok"
    assert len(payloads) == 4 and len(set(payloads)) == 1
    assert waits == [5, 5, 5]
    retries = [event["retry"] for event in agent.events if event.get("stage") == "model_recovery_retry"]
    assert [r["attempt"] for r in retries] == [1, 2, 3]
    assert all(r["max_retries"] is None and r["reason"] == "model_unavailable" for r in retries)
    assert [e.get("stage") for e in agent.events].count("provider_request_completed") == 1


@pytest.mark.parametrize("name", ["doubao", "zhipu"])
def test_chat_cancel_during_recovery_propagates_without_completing(monkeypatch, name):
    agent = _agent(name)
    agent.cancel_event = Event()
    calls = []

    def stream(**_):
        calls.append(1)
        yield CurlResponse("busy", 503)

    agent._curl_post_sse_raw_lines = stream
    monkeypatch.setattr("src.providers.model_recovery.sleep_with_cancel", lambda *_: agent.cancel_event.set())
    with pytest.raises(CancellationRequested):
        agent.Send(run_tools=False, stream=True)
    assert calls == [1]
    assert not any(e.get("stage") == "provider_request_completed" for e in agent.events)


@pytest.mark.parametrize("name", ["doubao", "zhipu"])
def test_unavailable_and_finite_errors_have_independent_budgets(monkeypatch, name):
    agent = _agent(name)
    agent.config.update(maxRetries=1)
    waits, attempts = [], []
    monkeypatch.setattr("src.providers.model_recovery.sleep_with_cancel", lambda delay, _: waits.append(delay))
    agent._wait_for_retry_with_jitter = lambda **kw: attempts.append(kw["attempt"])
    statuses = [503, 500, 503]

    def stream(**_):
        if statuses:
            yield CurlResponse("busy", statuses.pop(0))
            return
        yield json.dumps({"choices": [{"delta": {"content": "ok"}}]})

    agent._curl_post_sse_raw_lines = stream
    assert agent.Send(run_tools=False, stream=True) == "ok"
    assert waits == [5, 5] and attempts == [1]
    assert [e["retry"]["attempt"] for e in agent.events if e.get("stage") == "model_recovery_retry"] == [1, 2]


@pytest.mark.parametrize("name", ["doubao", "zhipu"])
@pytest.mark.parametrize("error", [
    {"code": "insufficient_quota", "status": 503, "message": "overloaded"},
    {"code": "rate_limit_exceeded", "status": 429, "message": "HTTP 503"},
    {"code": "server_error", "message": "Our servers are currently overloaded. Please try again later."},
])
def test_chat_never_treats_quota_or_text_as_unavailable(monkeypatch, name, error):
    agent = _agent(name)
    monkeypatch.setattr("src.providers.model_recovery.sleep_with_cancel", lambda *_: pytest.fail("unexpected replay"))
    agent._curl_post_sse_data_lines = lambda **_: iter([json.dumps({"error": error}), "[DONE]"])
    with pytest.raises(RuntimeError):
        agent._stream_chat_completions_with_retry(
            endpoint="chat/completions", url="https://example.invalid", headers={},
            payload_json="{}", stream_handler=None,
            **({"max_retries": 0, "retry_delay": 0} if name == "doubao" else {}),
        )


@pytest.mark.parametrize("received_id", [True, False])
def test_doubao_responses_recovery_preserves_tool_and_continues_without_replaying(monkeypatch, received_id):
    agent = _build_agent()
    effects, payloads, waits = [], [], []
    agent.tools.function_map["write_file"] = lambda: effects.append(1) or "saved"
    busy = {"type": "response.failed", "response": {"error": {"code": "server_is_overloaded", "message": "busy"}}}

    def stream(**kwargs):
        payloads.append(json.loads(kwargs["payload_json"]))
        if len(payloads) == 1:
            if received_id:
                yield json.dumps({"type": "response.created", "response": {"id": "resp_1"}})
            yield json.dumps(call_event())
            yield json.dumps(busy)
            return
        outputs = [item for item in payloads[-1]["input"] if item["type"] == "function_call_output"]
        assert [(x["call_id"], x["output"]) for x in outputs] == [("write-1", "saved")]
        yield json.dumps(busy if len(payloads) == 2 else completed_event())

    def wait(delay, _cancel):
        assert [m["content"] for m in agent.messages if m["role"] == "tool"] == ["saved"]
        waits.append(delay)

    agent._curl_post_sse_data_lines = stream
    monkeypatch.setattr("src.providers.model_recovery.sleep_with_cancel", wait)
    assert agent._send_via_responses(
        messages=[{"role": "user", "content": "write once"}], active_tools=[], run_tools=True,
    ) == "done"
    assert len(payloads) == 3 and payloads[1] == payloads[2]
    assert effects == [1]
    assert waits == [5, 5]


@pytest.mark.parametrize("endpoint", ["images/generations", "contents/generations/tasks", "machine_translation/matx_translate"])
def test_doubao_non_chat_requests_remain_bounded(monkeypatch, endpoint):
    agent = _build_agent()
    calls = []

    def post(**_):
        calls.append(1)
        return CurlResponse("busy", 503)

    agent._curl_post_once_raw = post
    monkeypatch.setattr("src.providers.model_recovery.sleep_with_cancel", lambda *_: pytest.fail("unexpected replay"))
    with pytest.raises(RuntimeError, match="503"):
        agent._post_json_with_retry(
            endpoint=endpoint, url="https://example.invalid", headers={}, payload_json="{}", max_retries=0, retry_delay=0,
        )
    assert calls == [1]
