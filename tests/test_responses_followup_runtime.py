"""Runtime integration tests for Responses batch followup ordering and recovery."""
from __future__ import annotations

import json
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from src.providers.openai_transport_errors import OpenAITransportError
from src.providers.responses_runtime_support import finish_responses_tools
from src.tool.tool_call_protocol import ToolCallExecution, to_openai_tool_call
from src.tool.tool_non_retryable_warning import build_non_retryable_tool_warning
from src.tool.tool_tasks import tool_task_scope
from tests.test_responses_followup import item_signature
from tests.test_responses_item_runtime_failure import _openai_agent


def _configure_runtime_agent():
    agent = _openai_agent()
    agent.internal_memory_enabled = False
    agent.config.update(
        toolResultSubmissionMaxChars=50000,
        toolContextCompactionEnabled=False,
        toolContextCompactionEveryToolCalls=1,
    )
    return agent


def _roi_payload(b64: str) -> str:
    return json.dumps(
        {
            "status": "success",
            "kind": "computer_use_roi",
            "observation_id": "obs-1",
            "window": {"id": 42, "title": "Test"},
            "roi": {
                "origin_x": 10,
                "origin_y": 20,
                "width": 32,
                "height": 24,
                "mime_type": "image/png",
                "base64_image": b64,
            },
        },
        ensure_ascii=False,
    )


def _call_item(call_id: str, name: str) -> dict:
    return {
        "type": "function_call",
        "id": f"fc-{call_id}",
        "call_id": call_id,
        "name": name,
        "arguments": "{}",
    }


def _completed_text(response_id: str, text: str) -> dict:
    return {
        "type": "response.completed",
        "response": {
            "id": response_id,
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}],
        },
    }


@pytest.mark.parametrize("order", ["image_then_text", "text_then_image"])
def test_responses_continuation_batch_keeps_outputs_contiguous_in_both_orders(order: str):
    agent = _configure_runtime_agent()
    executed: list[str] = []
    agent.tools.function_map["inspect_region"] = lambda: executed.append("inspect_region") or _roi_payload("Uk9J")
    agent.tools.function_map["activate_skill"] = (
        lambda: executed.append("activate_skill") or json.dumps({"status": "success", "skill": "computer-use"})
    )

    inspect_call = _call_item("call_00_inspect", "inspect_region")
    skill_call = _call_item("call_01_skill", "activate_skill")
    first_output = [inspect_call, skill_call] if order == "image_then_text" else [skill_call, inspect_call]
    expected_call_ids = [call["call_id"] for call in first_output]
    payloads: list[dict] = []

    def fake_stream(**kwargs):
        payloads.append(json.loads(kwargs["payload_json"]))
        if len(payloads) == 1:
            for item in first_output:
                yield json.dumps({"type": "response.output_item.done", "item": item})
            yield json.dumps({"type": "response.completed", "response": {"id": "resp-1", "output": first_output}})
            return
        yield json.dumps(_completed_text("resp-2", "continued"))

    agent._curl_post_sse_data_lines = fake_stream

    result = agent._send_via_responses(
        messages=[{"role": "user", "content": "inspect and activate"}],
        active_tools=[],
        run_tools=True,
        reasoning_effort="",
    )

    assert result == "continued"
    assert sorted(executed) == ["activate_skill", "inspect_region"]
    assert len(payloads) == 2
    tail = payloads[1]["input"][-5:]
    assert [item_signature(item) for item in tail] == [
        ("function_call", expected_call_ids[0]),
        ("function_call", expected_call_ids[1]),
        ("function_call_output", expected_call_ids[0]),
        ("function_call_output", expected_call_ids[1]),
        ("user", ""),
    ]
    assert tail[-1]["content"][1] == {"type": "input_image", "image_url": "data:image/png;base64,Uk9J"}


def test_responses_tool_recovery_reuses_followup_ordering_for_mixed_image_batch():
    agent = _configure_runtime_agent()
    agent.config["maxRetries"] = 1
    executed: list[str] = []
    inspect_done = threading.Event()
    skill_done = threading.Event()

    def inspect_region():
        executed.append("inspect_region")
        inspect_done.set()
        return _roi_payload("UkVD")

    def activate_skill():
        executed.append("activate_skill")
        skill_done.set()
        return json.dumps({"status": "success", "skill": "computer-use"})

    agent.tools.function_map["inspect_region"] = inspect_region
    agent.tools.function_map["activate_skill"] = activate_skill
    requests: list[dict] = []

    def fake_stream(**kwargs):
        requests.append(json.loads(kwargs["payload_json"]))
        if len(requests) == 1:
            yield json.dumps({"type": "response.output_item.done", "item": _call_item("call_00_inspect", "inspect_region")})
            yield json.dumps({"type": "response.output_item.done", "item": _call_item("call_01_skill", "activate_skill")})
            assert inspect_done.wait(2)
            assert skill_done.wait(2)
            raise OpenAITransportError("connection closed")
        yield json.dumps(_completed_text("resp-recovered", "recovered ok"))

    agent._curl_post_sse_data_lines = fake_stream

    result = agent._send_via_responses(
        messages=[{"role": "user", "content": "recover batch"}],
        active_tools=[],
        run_tools=True,
        reasoning_effort="",
    )

    assert result == "recovered ok"
    assert sorted(executed) == ["activate_skill", "inspect_region"]
    assert len(requests) == 2
    tail = requests[1]["input"][-6:]
    assert [item_signature(item) for item in tail] == [
        ("function_call", "call_00_inspect"),
        ("function_call", "call_01_skill"),
        ("function_call_output", "call_00_inspect"),
        ("function_call_output", "call_01_skill"),
        ("user", ""),
        ("developer", ""),
    ]
    assert tail[4]["content"][1]["image_url"] == "data:image/png;base64,UkVD"
    assert "response stream failed" in tail[5]["content"][0]["text"]


def test_exhausted_recovery_preserves_batch_tool_receipts_without_replay():
    agent = _configure_runtime_agent()
    agent.config["maxRetries"] = 0
    executed: list[str] = []
    agent.tools.function_map["inspect_region"] = lambda: executed.append("inspect_region") or _roi_payload("RVhI")
    agent.tools.function_map["activate_skill"] = lambda: executed.append("activate_skill") or '{"status":"success"}'

    def fake_stream(**kwargs):
        yield json.dumps({"type": "response.output_item.done", "item": _call_item("call_00_inspect", "inspect_region")})
        yield json.dumps({"type": "response.output_item.done", "item": _call_item("call_01_skill", "activate_skill")})
        raise OpenAITransportError("connection closed")

    agent._curl_post_sse_data_lines = fake_stream

    with pytest.raises(RuntimeError, match="recovery budget exhausted"):
        agent._send_via_responses(
            messages=[{"role": "user", "content": "recover exhausted"}],
            active_tools=[],
            run_tools=True,
            reasoning_effort="",
        )

    assert sorted(executed) == ["activate_skill", "inspect_region"]
    tool_messages = [message for message in agent.messages if message.get("role") == "tool"]
    assert [(m["tool_call_id"], m["name"]) for m in tool_messages] == [
        ("call_00_inspect", "inspect_region"),
        ("call_01_skill", "activate_skill"),
    ]


@pytest.mark.parametrize("order", ["blocked_then_invalid", "invalid_then_blocked"])
def test_finish_responses_tools_preserves_contiguous_receipts_and_warning_on_image_error(order: str):
    agent = _configure_runtime_agent()
    blocked = ToolCallExecution(
        func_name="read_only",
        call_id="A",
        cleaned_result='{"status":"permission_denied","retryable":false}',
    )
    invalid = ToolCallExecution(
        func_name="bad_image",
        call_id="C",
        cleaned_result='{"status":"success"}',
        images=({"base64": "AAAA", "detail": "invalid"},),
    )
    batch = [blocked, invalid] if order == "blocked_then_invalid" else [invalid, blocked]
    calls = [
        SimpleNamespace(call_id=execution.call_id, name=execution.func_name, arguments_json="{}")
        for execution in batch
    ]
    agent.Message("assistant", None, persist=False, tool_calls=[to_openai_tool_call(call) for call in calls])
    closed = []
    runner = SimpleNamespace(
        wait_for_executions=lambda _calls: list(batch),
        close=lambda: closed.append(True),
    )

    with pytest.raises(ValueError, match="Tool image detail must be high or original"):
        finish_responses_tools(
            agent,
            runner,
            calls,
            response_id="resp-err",
            stream=True,
            recovered=None,
            headers={},
        )

    assert closed == [True]
    expected_warning = build_non_retryable_tool_warning(blocked.func_name, blocked.cleaned_result)
    rebuilt_input = agent._build_responses_input(agent.messages)
    assert [item_signature(item) for item in rebuilt_input] == [
        ("function_call", batch[0].call_id),
        ("function_call", batch[1].call_id),
        ("function_call_output", batch[0].call_id),
        ("function_call_output", batch[1].call_id),
        ("developer", ""),
    ]
    assert rebuilt_input[-1]["content"] == [{"type": "input_text", "text": expected_warning}]


@pytest.mark.parametrize("size", [2048, 2049])
@pytest.mark.parametrize("kind", ["denied", "custom", "retryable"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("placement", ["valid", "standalone", "tool_output"])
def test_oversized_non_retryable_result_preserves_warning_and_artifact(
    tmp_path: Path, size: int, kind: str, reverse: bool, placement: str,
):
    agent = _configure_runtime_agent()
    agent.config["toolResultSubmissionMaxChars"] = 2048
    agent.memory = SimpleNamespace(current_memory_path=str(tmp_path / "memory.json"))
    payload = {
        "denied": {"status": "permission_denied", "retryable": False},
        "custom": {"status": "untrusted_status", "retryable": False},
        "retryable": {"status": "error", "retryable": True},
    }[kind]
    payload["text"] = "SYNTHETIC_MARKER"
    payload["text"] += "x" * (size - len(json.dumps(payload)))
    raw = json.dumps(payload)
    expected = build_non_retryable_tool_warning("check_resource", raw)

    source = ToolCallExecution("check_resource", "call_a", raw)
    image = {"base64": "Uk9J", "label": "sample", "detail": "high" if placement == "valid" else "invalid"}
    if placement == "tool_output":
        image["placement"] = "tool_output"
    other = ToolCallExecution("capture", "call_b", '{"status":"success"}', (image,))
    batch = [other, source] if reverse else [source, other]
    calls = [SimpleNamespace(call_id=e.call_id, name=e.func_name, arguments_json="{}") for e in batch]
    agent.Message("assistant", None, persist=False, tool_calls=[to_openai_tool_call(c) for c in calls])
    runner = SimpleNamespace(wait_for_executions=lambda _calls: batch, close=lambda: None)

    if placement == "valid":
        _, outgoing = finish_responses_tools(
            agent, runner, calls, response_id="offline", stream=True, recovered=None, headers={},
        )
        assert [item.get("call_id") for item in outgoing[:2]] == [e.call_id for e in batch]
    else:
        with pytest.raises(ValueError, match="Tool image detail must be high or original"):
            finish_responses_tools(
                agent, runner, calls, response_id="offline", stream=True, recovered=None, headers={},
            )

    saved_a = json.loads(next(m["content"] for m in agent.messages if m.get("tool_call_id") == "call_a"))
    artifacts = list(tmp_path.glob("tool_artifacts/*.json"))
    if size > 2048:
        assert saved_a["status"] == "tool_result_submission_error"
        assert len(artifacts) == 1 and Path(saved_a["artifact_path"]) == artifacts[0]
        assert "SYNTHETIC_MARKER" not in json.dumps(agent.messages)
    else:
        assert saved_a == payload and not artifacts

    warnings = [m["content"] for m in agent.messages if m.get("role") == "developer"]
    assert warnings == ([expected] if expected else [])
    assert all("SYNTHETIC_MARKER" not in w and "untrusted_status" not in w for w in warnings)


@pytest.mark.parametrize("status", ["permission_denied", "error"])
@pytest.mark.parametrize("recovered", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_oversized_non_retryable_result_delivers_warning_once_in_continuation_and_recovery(
    tmp_path: Path, status: str, recovered: bool, reverse: bool,
):
    agent = _configure_runtime_agent()
    agent.config.update(toolResultSubmissionMaxChars=2048, maxRetries=1)
    agent.memory = SimpleNamespace(current_memory_path=str(tmp_path / "memory.json"))
    raw = json.dumps({"status": status, "retryable": status == "error", "text": "SYNTHETIC_DATA" + "x" * 4096})
    started = {"check_resource": threading.Event(), "sample": threading.Event()}
    ran: list[str] = []

    def check_resource():
        ran.append("check_resource")
        started["check_resource"].set()
        return raw

    def sample():
        ran.append("sample")
        started["sample"].set()
        return '{"status":"success","base64_image":"Uk9J","mime_type":"image/png"}'

    agent.tools.function_map.update(check_resource=check_resource, sample=sample)
    names = ["sample", "check_resource"] if reverse else ["check_resource", "sample"]
    batch = [_call_item(f"call_{name}", name) for name in names]
    requests: list[list[dict]] = []

    def fake_stream(**kwargs):
        requests.append(json.loads(kwargs["payload_json"])["input"])
        if len(requests) == 1:
            for call in batch:
                yield json.dumps({"type": "response.output_item.done", "item": call})
            if recovered:
                assert all(ev.wait(5) for ev in started.values())
                raise OpenAITransportError("connection closed")
            yield json.dumps({"type": "response.completed", "response": {"id": "r1", "output": batch}})
            return
        yield json.dumps(_completed_text("r2", "done"))

    agent._curl_post_sse_data_lines = fake_stream
    with tool_task_scope(agent):
        outcome = agent._send_via_responses(
            messages=[{"role": "user", "content": "check oversized"}],
            active_tools=[],
            run_tools=True,
            reasoning_effort="",
        )

    assert outcome == "done" and len(requests) == 2 and sorted(ran) == sorted(names)
    items = requests[1]
    receipt = json.loads(
        next(x["output"] for x in items if x.get("type") == "function_call_output" and x["call_id"] == "call_check_resource")
    )
    assert receipt["status"] == "tool_result_submission_error"
    artifacts = list(tmp_path.glob("tool_artifacts/*.json"))
    assert len(artifacts) == 1 and str(artifacts[0]) == receipt["artifact_path"]
    assert "SYNTHETIC_DATA" not in json.dumps([items, agent.messages])
    expected = build_non_retryable_tool_warning("check_resource", raw)
    expected_list = [expected] if expected else []
    history = [m["content"] for m in agent.messages if m.get("role") == "developer" and "non-retryable result" in m["content"]]
    wire = [
        p["text"]
        for x in items
        if x.get("role") == "developer"
        for p in x["content"]
        if "non-retryable result" in p["text"]
    ]
    assert history == wire == expected_list
