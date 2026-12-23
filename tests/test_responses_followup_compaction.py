"""Offline integration tests for Responses batch transient delivery across compaction and rebuilds."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from src.providers.openai_transport_errors import OpenAITransportError
from src.tool.tool_tasks import tool_task_scope
from tests.test_deepseek_chat_runtime import _build_deepseek_agent
from tests.test_responses_followup import item_signature
from tests.test_tool_task_context_compaction import _checkpoint, _resp_call, _resp_text


def _deepseek_responses_agent(*, gate: bool, recover: bool):
    agent = _build_deepseek_agent()
    agent.config.update(
        responsesApi=True,
        responsesReplayReasoningItems=False,
        toolContextCompactionEnabled=gate,
        toolContextCompactionEveryToolCalls=30,
        toolContextCompactionInputTokens=200000,
        maxRetries=int(recover),
        toolExecutionTimeoutSec=12,
    )
    del agent._get_messages_with_memory
    agent.memory = SimpleNamespace(build_messages_with_memory=lambda msgs: list(msgs))
    if gate:
        agent._tool_context_compaction_window_state().add_tool_executions(28)
    return agent


def _roi_payload(b64: str) -> str:
    return json.dumps(
        {
            "status": "success",
            "kind": "computer_use_roi",
            "observation_id": "offline-only",
            "window": {"id": 1, "title": "offline"},
            "roi": {
                "origin_x": 0,
                "origin_y": 0,
                "width": 1,
                "height": 1,
                "mime_type": "image/png",
                "base64_image": b64,
            },
        },
        ensure_ascii=False,
    )


def _local_image_payload(b64: str, *, detail: str = "original") -> str:
    return json.dumps(
        {
            "status": "success",
            "kind": "local_image",
            "base64_image": b64,
            "mime_type": "image/png",
            "detail": detail,
            "image_path": "synthetic.png",
            "width": 1,
            "height": 1,
        },
        ensure_ascii=False,
    )


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("gate", [False, True])
@pytest.mark.parametrize("recover", [False, True])
@pytest.mark.parametrize("denied", [False, True])
def test_responses_batch_transient_matrix_delivers_and_releases_cleanly(
    reverse: bool,
    native: bool,
    gate: bool,
    recover: bool,
    denied: bool,
):
    agent = _deepseek_responses_agent(gate=gate, recover=recover)
    ran: list[str] = []

    def observe():
        ran.append("A")
        return _local_image_payload("Uk9J") if native else _roi_payload("Uk9J")

    def skill():
        ran.append("B")
        if denied:
            return '{"status":"permission_denied","retryable":false,"error":"RAW_DENIED_SECRET"}'
        return '{"status":"success"}'

    agent.tools.function_map.update(inspect_region=observe, view_image=observe, activate_skill=skill)
    call_a = {
        "type": "function_call",
        "id": "item_0",
        "call_id": "call_00_img",
        "name": "view_image" if native else "inspect_region",
        "status": "completed",
        "arguments": "{}",
    }
    call_b = {
        "type": "function_call",
        "id": "item_1",
        "call_id": "call_01_skill",
        "name": "activate_skill",
        "status": "completed",
        "arguments": "{}",
    }
    batch = [call_b, call_a] if reverse else [call_a, call_b]
    expected_call_ids = [item["call_id"] for item in batch]
    payloads: list[dict] = []

    def stream(**kwargs):
        payload = json.loads(kwargs["payload_json"])
        payloads.append(payload)
        if len(payloads) == 1:
            for item in batch:
                yield json.dumps({"type": "response.output_item.done", "item": item})
            if recover:
                raise OpenAITransportError("connection closed")
            result = {"id": "r0", "status": "completed", "output": batch}
        elif len(payloads) == 2 and gate:
            assert any(tool["name"] == "compact_tool_context" for tool in payload["tools"])
            result = _resp_call(
                "r1",
                "compaction",
                "compact_tool_context",
                {
                    "action": "replace",
                    "reason": "offline compaction",
                    "summary": _checkpoint("Observed batch image.", "Continue."),
                },
            )
            for item in result["output"]:
                item["id"] = "item_compact"
                yield json.dumps({"type": "response.output_item.done", "item": item})
        else:
            result = _resp_text("last", "completed")
        yield json.dumps({"type": "response.completed", "response": result})

    agent._curl_post_sse_data_lines = stream

    with tool_task_scope(agent):
        outcome = agent._send_via_responses(
            messages=list(agent.messages),
            active_tools=[],
            run_tools=True,
            reasoning_effort="",
        )

    assert outcome == "completed"
    assert sorted(ran) == ["A", "B"]
    assert "data:image/png;base64,Uk9J" not in json.dumps(agent.messages, ensure_ascii=False)

    second_input = payloads[1]["input"]
    call_start = next(index for index, item in enumerate(second_input) if item.get("call_id") == expected_call_ids[0])
    assert [item_signature(item) for item in second_input[call_start : call_start + 4]] == [
        ("function_call", expected_call_ids[0]),
        ("function_call", expected_call_ids[1]),
        ("function_call_output", expected_call_ids[0]),
        ("function_call_output", expected_call_ids[1]),
    ]

    image_counts = [json.dumps(p["input"]).count("data:image/png;base64,Uk9J") for p in payloads]
    recovery_counts = [json.dumps(p["input"]).count("response stream failed") for p in payloads]
    warning_counts = [json.dumps(p["input"]).count("non-retryable result (permission_denied)") for p in payloads]

    assert image_counts[1] == 1 and sum(image_counts) == 1
    assert recovery_counts[1] == int(recover) and sum(recovery_counts) == int(recover)
    assert warning_counts[1] == int(denied)
    if gate:
        assert len(payloads) == 3
        assert warning_counts[2] == 0
    if native:
        assert any(
            isinstance(item.get("output"), list)
            and item.get("call_id") == "call_00_img"
            and any(
                part.get("detail") == "original" and part.get("image_url") == "data:image/png;base64,Uk9J"
                for part in item["output"]
            )
            for item in second_input
        )
    else:
        assert any(
            item.get("role") == "user"
            and any(part.get("type") == "input_image" for part in item.get("content", []))
            for item in second_input
        )

    developer_text = json.dumps(
        [item for item in second_input if isinstance(item, dict) and item.get("role") == "developer"],
        ensure_ascii=False,
    )
    assert "RAW_DENIED_SECRET" not in developer_text


@pytest.mark.parametrize("native", [False, True])
def test_session_compaction_rebuild_preserves_batch_transient_then_releases(native: bool):
    agent = _deepseek_responses_agent(gate=False, recover=True)
    agent.config.update(
        sessionContextCompactionEnabled=True,
        modelContextWindowTokens=200,
        sessionContextCompactionThresholdPercent=80,
        sessionContextCompactionRetainPercent=16,
        sessionContextCompactionMaxAttempts=3,
    )
    agent.messages = [
        {"role": "user", "content": "earlier turn " + ("x" * 600)},
        {"role": "assistant", "content": "earlier answer " + ("y" * 600)},
        {"role": "user", "content": "current task"},
    ]
    ran: list[str] = []
    agent.tools.function_map["observe"] = lambda: ran.append("A") or (
        _local_image_payload("U0VT") if native else _roi_payload("U0VT")
    )
    agent.tools.function_map["check"] = lambda: ran.append("B") or '{"status":"permission_denied","retryable":false}'
    call_a = {"type": "function_call", "id": "i0", "call_id": "call_sess_a", "name": "observe", "arguments": "{}"}
    call_b = {"type": "function_call", "id": "i1", "call_id": "call_sess_b", "name": "check", "arguments": "{}"}

    trigger_calls = {"count": 0}
    real_prepare = agent._prepare_session_context_compaction_if_needed

    def trigger_on_second_request(active_tools, *, observed_input_tokens=None):
        trigger_calls["count"] += 1
        if trigger_calls["count"] < 3:
            return False
        return real_prepare(active_tools, observed_input_tokens=observed_input_tokens)

    agent._prepare_session_context_compaction_if_needed = trigger_on_second_request
    payloads: list[dict] = []
    session_summary = {
        "task_anchor": "Continue from verified observation.",
        "completed_facts": ["Observed image before session compaction."],
        "changed_state": [],
        "verification": [],
        "failed_attempts": [],
        "remaining_steps": ["Finish."],
        "immediate_next_step": "Finish.",
        "critical_context": ["Do not replay earlier tools."],
    }

    def stream(**kwargs):
        payload = json.loads(kwargs["payload_json"])
        payloads.append(payload)
        if len(payloads) == 1:
            yield json.dumps({"type": "response.output_item.done", "item": call_a})
            yield json.dumps({"type": "response.output_item.done", "item": call_b})
            raise OpenAITransportError("connection closed")
        if len(payloads) == 2:
            assert any(tool["name"] == "compact_session_context" for tool in payload["tools"])
            result = _resp_call(
                "r-sess",
                "call_compact_sess",
                "compact_session_context",
                {
                    "reason": "limit reached",
                    "summary": session_summary,
                },
            )
            for item in result["output"]:
                item["id"] = "i-sess"
                yield json.dumps({"type": "response.output_item.done", "item": item})
            yield json.dumps({"type": "response.completed", "response": result})
            return
        yield json.dumps({"type": "response.completed", "response": _resp_text("r-end", "done")})

    agent._curl_post_sse_data_lines = stream

    with tool_task_scope(agent):
        outcome = agent._send_via_responses(
            messages=list(agent.messages),
            active_tools=[],
            run_tools=True,
            reasoning_effort="",
        )

    assert outcome == "done"
    assert sorted(ran) == ["A", "B"]
    assert len(payloads) == 3
    assert [json.dumps(p["input"]).count("data:image/png;base64,U0VT") for p in payloads] == [0, 1, 0]
    assert [json.dumps(p["input"]).count("response stream failed") for p in payloads] == [0, 1, 0]
    assert json.dumps(payloads[1]["input"]).count("non-retryable result (permission_denied)") == 1
    assert "data:image/png;base64,U0VT" not in json.dumps(agent.messages, ensure_ascii=False)
