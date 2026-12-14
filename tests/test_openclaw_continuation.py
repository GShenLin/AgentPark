import pytest

from src.harness.openclaw_continuation import OpenClawContinuation


def chat(run="follow", state="final", **data):
    return {"sessionKey": "parent", "runId": run, "seq": 1, "state": state,
            "message": {"role": "assistant", "content": [{"type": "text", "text": "summary"}]}, **data}


def test_yields_and_foreign_sessions_cannot_finalize_parent():
    router = OpenClawContinuation("parent", "initial", None)
    router.chat(chat(run="initial"))
    router.chat(chat(run="child", sessionKey="foreign"))
    router.chat(chat(yielded=True))
    assert router.result is None
    router.chat(chat(run="second-follow"))
    assert router.result == {"payloads": [{"text": "summary"}]}


def test_continuation_can_arrive_before_original_rpc_result():
    events = []
    router = OpenClawContinuation("parent", "initial", events.append)
    router.agent({"sessionKey": "parent", "runId": "follow", "stream": "assistant", "data": {"delta": "summary"}})
    router.chat(chat(state="delta", deltaText="summary"))
    router.chat(chat())
    assert len(events) == 1
    assert events[0]["data"]["delta"] == "summary"
    assert router.result["payloads"][0]["text"] == "summary"


@pytest.mark.parametrize("state", ["error", "aborted"])
def test_continuation_failure_is_explicit(state):
    router = OpenClawContinuation("parent", "initial", None)
    with pytest.raises(RuntimeError, match=state):
        router.chat(chat(state=state, errorMessage="native failure"))


def test_initial_agent_stream_and_foreign_tool_isolation():
    events = []
    router = OpenClawContinuation("parent", "initial", events.append)
    router.agent({"runId": "initial", "stream": "assistant", "data": {"delta": "progress"}})
    router.agent({"runId": "child", "stream": "tool", "data": {}})
    router.agent({"sessionKey": "foreign", "runId": "other", "stream": "tool", "data": {}})
    assert len(events) == 1


@pytest.mark.parametrize("payload", [chat(state="unknown"), chat(message={"role": "user", "content": []})])
def test_invalid_parent_continuation_is_not_silently_accepted(payload):
    router = OpenClawContinuation("parent", "initial", None)
    with pytest.raises(ValueError):
        router.chat(payload)
