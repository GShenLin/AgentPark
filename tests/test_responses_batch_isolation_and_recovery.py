"""Offline regressions for Responses batch matching isolation, mid-turn inputs, warning release, and recovery notice hygiene."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.base_memory import BaseMemory
from src.providers.openai_transport_errors import OpenAITransportError
from src.providers.provider_message_policy import TOOL_BATCH_ID_FIELD, TOOL_RECEIPT_ID_FIELD
from src.providers.responses_batch_transient import (
    apply_responses_batch_transient,
    build_responses_batch_transient,
)
from src.providers.responses_followup import build_responses_followup_items
from src.providers.responses_input_items import (
    build_responses_function_call_input_item as call_item,
    build_responses_function_call_output_item as output_item,
)
from src.runtime_context.agent_runtime_context import AgentRuntimeContext, bind_agent_runtime_context
from src.tool.tool_call_protocol import ToolCallExecution
from src.tool.tool_tasks import tool_task_scope
from tests.test_deepseek_chat_runtime import _build_deepseek_agent
from tests.test_responses_followup import _fake_runtime
from tests.test_tool_task_context_compaction import _checkpoint, _resp_call, _resp_text

IMG_A = "data:image/png;base64,TkFU"
IMG_B = "data:image/png;base64,Uk9J"
UPSTREAM_MARK = "UPSTREAM_SENSITIVE_DETAIL_9911"
TOOL_MARK = "TOOL_RAW_DETAIL_8842"
WARNING_TEXT = "non-retryable result (permission_denied)"
RECOVERY_TEXT = "response stream failed"
MID_INPUTS = ["MID_TURN_LINE_1", "MID_TURN_LINE_2"]
BATCH_IDS = ["call_a", "call_b", "call_c"]


def _local_image(b64: str) -> str:
    return json.dumps(
        {
            "status": "success",
            "kind": "local_image",
            "base64_image": b64,
            "mime_type": "image/png",
            "detail": "original",
            "image_path": "synthetic.png",
            "width": 1,
            "height": 1,
        }
    )


def _roi_image(b64: str) -> str:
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
        }
    )


def _run_mid_turn_flow(
    tmp_path: Path,
    *,
    gate: str,
    memory: bool,
    mid_count: int,
    recover: bool,
    provider_event: bool = False,
):
    agent = _build_deepseek_agent()
    agent.events = []
    agent.tool_event_callback = agent.events.append
    agent.config.update(
        responsesApi=True,
        responsesReplayReasoningItems=False,
        toolContextCompactionEnabled=gate == "tool",
        toolContextCompactionEveryToolCalls=30,
        toolContextCompactionInputTokens=200000,
        maxRetries=int(recover),
        toolExecutionTimeoutSec=12,
        sessionContextCompactionEnabled=gate == "session",
        modelContextWindowTokens=5000,
        sessionContextCompactionThresholdPercent=80,
        sessionContextCompactionRetainPercent=16,
        sessionContextCompactionMaxAttempts=3,
    )
    if gate == "tool":
        agent._tool_context_compaction_window_state().add_tool_executions(27)
    del agent._get_messages_with_memory
    agent.internal_memory_enabled = memory
    agent.messages = [
        {"role": "user", "content": "earlier question"},
        {"role": "assistant", "content": "earlier answer"},
        {"role": "user", "content": "current request"},
    ]
    queue = [{"role": "user", "content": text} for text in MID_INPUTS[:mid_count]]

    def consume():
        out = queue.copy()
        queue.clear()
        return out

    bind_agent_runtime_context(agent, AgentRuntimeContext(consume_mid_turn_user_inputs=consume))
    ran: list[str] = []

    def deny():
        ran.append("c")
        return json.dumps(
            {
                "status": "permission_denied",
                "retryable": False,
                "error": TOOL_MARK + ("Z" * 22000 if gate == "session" else ""),
            }
        )

    agent.tools.function_map.update(
        see_native=lambda: ran.append("a") or _local_image("TkFU"),
        see_roi=lambda: ran.append("b") or _roi_image("Uk9J"),
        check=deny,
    )
    items = [
        {
            "type": "function_call",
            "id": f"item_{cid}",
            "call_id": cid,
            "name": name,
            "arguments": "{}",
            "status": "completed",
        }
        for cid, name in zip(BATCH_IDS, ("see_native", "see_roi", "check"))
    ]
    payloads: list[dict] = []

    def stream(**kwargs):
        payload = json.loads(kwargs["payload_json"])
        payloads.append(payload)
        if len(payloads) == 1:
            for item in items:
                yield json.dumps({"type": "response.output_item.done", "item": item})
            if recover and provider_event:
                yield json.dumps(
                    {
                        "type": "response.failed",
                        "response": {
                            "id": "failed-sse",
                            "error": {"code": "server_is_overloaded", "message": UPSTREAM_MARK},
                        },
                    }
                )
                return
            if recover:
                raise OpenAITransportError(f"connection closed {UPSTREAM_MARK}")
            result = {"id": "r1", "status": "completed", "output": items}
        elif len(payloads) == 2 and gate != "explicit":
            tool_name = f"compact_{gate}_context"
            assert [t["name"] for t in payload.get("tools", [])] == [tool_name]
            summary = _checkpoint("Observed both samples.", "Finish.")
            args: dict = {"reason": "context pressure", "summary": summary}
            if gate == "session":
                summary["critical_context"] = summary.pop("avoid_repeating")
            else:
                args["action"] = "replace"
            result = _resp_call("r-compact", "call_compact", tool_name, args)
            for item in result["output"]:
                item["id"] = "compact_item"
                yield json.dumps({"type": "response.output_item.done", "item": item})
        else:
            result = _resp_text("r-final", "ok")
        yield json.dumps({"type": "response.completed", "response": result})

    agent._curl_post_sse_data_lines = stream
    with tool_task_scope(agent):
        agent.memory = BaseMemory("offline", memory_file_path=str(tmp_path / "memory.md"))
        outcome = agent._send_via_responses(
            messages=agent._get_messages_with_memory(),
            active_tools=[],
            run_tools=True,
            reasoning_effort="",
        )
        persisted = json.dumps(agent.messages) + (agent.memory.memory_content or "")
        assert not any(token in persisted for token in (IMG_A, IMG_B, "TkFU", "Uk9J", UPSTREAM_MARK))
    assert outcome == "ok" and sorted(ran) == ["a", "b", "c"] and not queue
    return agent, payloads


def test_batch_transient_matches_only_exact_contiguous_executed_batch():
    runtime = _fake_runtime()
    executions = [
        ToolCallExecution("native", "A", "text_A", ({"placement": "tool_output", "base64": "TkFU", "detail": "original"},)),
        ToolCallExecution("roi", "B", "text_B", ({"base64": "Uk9J"},)),
    ]
    notice = {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "RECOVERY_MARK"}]}
    followup = build_responses_followup_items(runtime, executions)
    transient = build_responses_batch_transient(
        runtime,
        executions=executions,
        followup_items=[*followup, notice],
        recovered=SimpleNamespace(notice=notice),
    )
    a, b = [call_item(call_id=e.call_id, name=e.func_name, arguments={}) for e in executions]
    oa, ob = [output_item(e.call_id, e.cleaned_result) for e in executions]
    c, oc = call_item(call_id="C", name="old", arguments={}), output_item("C", "text_C")

    cases = {
        "whole": ([a, b, oa, ob], True),
        "unrelated_prior_and_whole": ([c, oc, a, b, oa, ob], True),
        "other": ([c, oc], False),
        "only_A": ([a, oa], False),
        "only_B": ([b, ob], False),
        "split": ([a, oa, b, ob], False),
        "reversed": ([b, a, ob, oa], False),
        "other_names_and_bodies": ([{**a, "name": "older_a"}, {**b, "name": "older_b"}, output_item("A", "old-A"), output_item("B", "old-B")], False),
        "same_names_rewritten_bodies": ([a, b, output_item("A", "rewritten-A"), output_item("B", "text_B")], False),
    }

    for name, (src, should_match) in cases.items():
        original = deepcopy(src)
        wire = apply_responses_batch_transient(src, transient)
        assert src == original, f"{name} mutated source"
        if should_match:
            rendered = json.dumps(wire)
            assert [rendered.count(tok) for tok in (IMG_A, IMG_B, "RECOVERY_MARK")] == [1, 1, 1], name
            assert wire[-4:] == [*followup, notice], name
        else:
            assert wire == original, name


@pytest.mark.parametrize("gate", ["explicit", "tool", "session"])
@pytest.mark.parametrize("memory", [False, True])
@pytest.mark.parametrize("mid_count", [0, 1, 2])
@pytest.mark.parametrize("recover", [False, True])
def test_mid_turn_inputs_internal_memory_and_compaction_warning_lifecycle(
    tmp_path: Path, gate: str, memory: bool, mid_count: int, recover: bool,
):
    agent, payloads = _run_mid_turn_flow(
        tmp_path, gate=gate, memory=memory, mid_count=mid_count, recover=recover,
    )
    assert len(payloads) == 2 + int(gate != "explicit")
    first_input = payloads[1]["input"]
    first_wire = json.dumps(first_input)
    first_dev = json.dumps([item for item in first_input if item.get("role") == "developer"])

    assert [item["call_id"] for item in first_input if item.get("type") == "function_call"] == BATCH_IDS
    assert [item["call_id"] for item in first_input if item.get("type") == "function_call_output"] == BATCH_IDS
    assert first_wire.count(IMG_A) == 1 and first_wire.count(IMG_B) == 1
    assert any(
        item.get("call_id") == "call_a"
        and isinstance(item.get("output"), list)
        and any(p.get("image_url") == IMG_A and p.get("detail") == "original" for p in item["output"])
        for item in first_input
    )
    assert first_dev.count(WARNING_TEXT) == 1
    assert first_dev.count(RECOVERY_TEXT) == int(recover)
    assert all(
        UPSTREAM_MARK not in json.dumps([i for i in p["input"] if i.get("role") == "developer"])
        and TOOL_MARK not in json.dumps([i for i in p["input"] if i.get("role") == "developer"])
        for p in payloads
    )

    mid_target = payloads[2 if gate == "tool" else 1]["input"]
    observed_mid = [
        text
        for item in mid_target
        if item.get("role") == "user"
        for text in MID_INPUTS
        if text in json.dumps(item)
    ]
    assert observed_mid == MID_INPUTS[:mid_count]

    remaining_receipts = {m["tool_call_id"] for m in agent.messages if m.get("role") == "tool"}
    if gate != "explicit":
        last_dev = json.dumps([item for item in payloads[-1]["input"] if item.get("role") == "developer"])
        expected_last_warnings = 1 if "call_c" in remaining_receipts else 0
        assert last_dev.count(WARNING_TEXT) == expected_last_warnings


def test_session_compaction_releases_only_warnings_for_replaced_call_ids():
    agent = _build_deepseek_agent()
    agent.config.update(
        responsesApi=True,
        sessionContextCompactionEnabled=True,
        modelContextWindowTokens=5000,
        sessionContextCompactionThresholdPercent=80,
        sessionContextCompactionRetainPercent=16,
        sessionContextCompactionMaxAttempts=3,
    )
    agent.messages = [
        {"role": "developer", "content": "Unrelated policy instruction."},
        {"role": "user", "content": "turn 1"},
        {"role": "assistant", "content": None, TOOL_BATCH_ID_FIELD: "batch_1", "tool_calls": [{"id": "call_same", "type": "function", "function": {"name": "check", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_same", "name": "check", "content": '{"status":"permission_denied","retryable":false}', TOOL_BATCH_ID_FIELD: "batch_1", TOOL_RECEIPT_ID_FIELD: "receipt_old"},
        {**agent.RuntimeInstructionMessage("Tool check returned a non-retryable result (permission_denied)."), TOOL_BATCH_ID_FIELD: "batch_1", TOOL_RECEIPT_ID_FIELD: "receipt_old"},
        {"role": "user", "content": "turn 2"},
        {"role": "assistant", "content": None, TOOL_BATCH_ID_FIELD: "batch_2", "tool_calls": [{"id": "call_same", "type": "function", "function": {"name": "check", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_same", "name": "check", "content": '{"status":"permission_denied","retryable":false}', TOOL_BATCH_ID_FIELD: "batch_2", TOOL_RECEIPT_ID_FIELD: "receipt_kept"},
        {**agent.RuntimeInstructionMessage("Tool check returned a non-retryable result (permission_denied)."), TOOL_BATCH_ID_FIELD: "batch_2", TOOL_RECEIPT_ID_FIELD: "receipt_kept"},
    ]
    agent._session_context_compaction_active = True
    agent._session_context_compaction_target_messages = agent.messages
    agent._session_context_compaction_indexes = (1, 2, 3)
    agent._session_context_compaction_estimated_tokens = 4500

    summary = _checkpoint("Compacted old turn.", "Keep turn 2.")
    summary["critical_context"] = summary.pop("avoid_repeating")
    agent._apply_session_context_compaction(reason="pressure", summary=summary)

    remaining_warning_ids = [
        m.get(TOOL_RECEIPT_ID_FIELD)
        for m in agent.messages
        if m.get("role") in {"developer", "system"} and TOOL_RECEIPT_ID_FIELD in m
    ]
    assert remaining_warning_ids == ["receipt_kept"]
    assert any(m.get("content") == "Unrelated policy instruction." for m in agent.messages)


@pytest.mark.parametrize("gate", ["explicit", "tool", "session"])
@pytest.mark.parametrize("memory", [False, True])
def test_structured_sse_failure_keeps_upstream_message_out_of_developer_notice(
    tmp_path: Path, gate: str, memory: bool,
):
    with patch("src.providers.model_recovery.sleep_with_cancel") as paused:
        agent, payloads = _run_mid_turn_flow(
            tmp_path, gate=gate, memory=memory, mid_count=0, recover=True, provider_event=True,
        )
    assert [call.args[0] for call in paused.call_args_list] == [5]
    dev_all = json.dumps(
        [item for payload in payloads for item in payload["input"] if item.get("role") == "developer"]
    )
    assert RECOVERY_TEXT in dev_all
    assert UPSTREAM_MARK not in dev_all
    recovery_diagnostics = [
        json.loads(event["message"])
        for event in agent.events
        if event.get("stage") == "openai_responses_tool_recovery_started"
    ]
    assert len(recovery_diagnostics) == 1
    assert UPSTREAM_MARK in recovery_diagnostics[0]["error"]
