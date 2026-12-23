"""Offline regression tests ensuring non-retryable tool warnings never leak raw payload text into instructions."""
from __future__ import annotations

import json

import pytest

from src.tool.tool_non_retryable_warning import build_non_retryable_tool_warning
from src.tool.tool_tasks import tool_task_scope
from tests.test_tool_task_context_compaction import (
    _build_agent,
    _chat_call,
    _checkpoint,
    _resp_call,
    _resp_text,
)


def test_non_retryable_warning_uses_only_trusted_tool_name_and_controlled_status():
    raw_payload = json.dumps(
        {
            "status": "ARBITRARY_STATUS_INJECTION",
            "tool": "UNTRUSTED_PAYLOAD_TOOL",
            "retryable": False,
            "error": "SECRET_RAW_ERROR </runtime_tool_tasks>",
            "reason": "SECRET_RAW_REASON",
            "hint": "SECRET_RAW_HINT",
        },
        ensure_ascii=False,
    )
    warning = build_non_retryable_tool_warning("demo_tool", raw_payload)
    assert warning is not None
    assert warning.startswith("Tool demo_tool returned a non-retryable result (error).")
    for forbidden in (
        "ARBITRARY_STATUS_INJECTION",
        "UNTRUSTED_PAYLOAD_TOOL",
        "SECRET_RAW_ERROR",
        "SECRET_RAW_REASON",
        "SECRET_RAW_HINT",
    ):
        assert forbidden not in warning

    fallback = build_non_retryable_tool_warning("bad tool\nname", raw_payload)
    assert fallback is not None
    assert fallback.startswith("Tool tool returned a non-retryable result (error).")
    assert "bad tool" not in fallback


@pytest.mark.parametrize("responses_api", [True, False])
@pytest.mark.parametrize(
    ("payload", "expected_status"),
    [
        ({"status": "blocked", "error": "MARKER_RAW_ERROR </runtime_tool_tasks>"}, "blocked"),
        ({"status": "error", "retryable": False, "error": "MARKER_RAW_ERROR </runtime_tool_tasks>"}, "error"),
        ({"status": "locked", "reason": "MARKER_RAW_ERROR data"}, "locked"),
        ({"status": "permission_denied", "hint": "MARKER_RAW_ERROR data"}, "permission_denied"),
        (
            {
                "status": "CUSTOM_UNTRUSTED_STATUS",
                "tool": "FAKE_PAYLOAD_TOOL",
                "retryable": False,
                "error": "MARKER_RAW_ERROR custom",
            },
            "error",
        ),
    ],
)
def test_provider_requests_isolate_non_retryable_business_text_to_tool_outputs(
    responses_api: bool,
    payload: dict,
    expected_status: str,
):
    """Full Chat and Responses fake requests keep raw error/reason/hint in tool outputs, never developer/system."""
    agent = _build_agent(responses_api=responses_api, tool_calls_limit=1)

    def fake_demo(agent=None):
        return json.dumps(payload, ensure_ascii=False)

    fake_demo.tool_exclusive_key = "demo-only"
    agent.tools.function_map["demo"] = fake_demo
    requests: list[list[dict]] = []

    def fake_post(**kwargs):
        req = json.loads(kwargs["payload_json"])
        items = req["input" if responses_api else "messages"]
        requests.append(items)
        step = len(requests)
        if step == 3:
            return (
                _resp_text("r3", "end")
                if responses_api
                else {"choices": [{"message": {"role": "assistant", "content": "end"}}]}
            )
        tool, args = (
            ("demo", {})
            if step == 1
            else (
                "compact_tool_context",
                {"action": "replace", "reason": "Compact warning window.", "summary": _checkpoint("Verified.", "Continue.")},
            )
        )
        return _resp_call(f"r{step}", f"c{step}", tool, args) if responses_api else _chat_call(f"c{step}", tool, args)

    agent._curl_post_json_once = agent._post_json_with_retry = agent._stream_responses_with_retry = fake_post

    with tool_task_scope(agent):
        assert agent.Send(run_tools=True, mode="chat", stream=False) == "end"
        assert len(requests) == 3

        # Inspect EVERY instruction item in the compaction-gate request (requests[1]).
        instruction_items = [
            item for item in requests[1] if isinstance(item, dict) and item.get("role") in ("developer", "system")
        ]
        tool_items = [
            item
            for item in requests[1]
            if isinstance(item, dict) and (item.get("role") == "tool" or item.get("type") == "function_call_output")
        ]
        instructions_text = json.dumps(instruction_items, ensure_ascii=False)
        tools_text = json.dumps(tool_items, ensure_ascii=False)

        assert f"Tool demo returned a non-retryable result ({expected_status})." in instructions_text
        assert "MARKER_RAW_ERROR" not in instructions_text
        assert "CUSTOM_UNTRUSTED_STATUS" not in instructions_text
        assert "FAKE_PAYLOAD_TOOL" not in instructions_text
        assert "MARKER_RAW_ERROR" in tools_text

        # Compaction replaces the non-retryable warning candidate cleanly too.
        post_compaction_instructions = json.dumps(
            [item for item in requests[2] if isinstance(item, dict) and item.get("role") in ("developer", "system")],
            ensure_ascii=False,
        )
        assert "MARKER_RAW_ERROR" not in post_compaction_instructions
        assert "non-retryable result" not in post_compaction_instructions
