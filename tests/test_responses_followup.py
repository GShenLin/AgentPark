"""Unit tests for Responses batch tool followup item assembly."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.providers.openai_agent import OpenAIAgent
from src.providers.responses_batch_transient import (
    apply_responses_batch_transient,
    build_responses_batch_transient,
)
from src.providers.responses_followup import build_responses_followup_items
from src.tool.tool_call_protocol import ToolCallExecution
from src.tool.tool_non_retryable_warning import build_non_retryable_tool_warning


def item_signature(item: dict) -> tuple[str, str]:
    if item.get("type") in {"function_call", "function_call_output"}:
        return (str(item["type"]), str(item.get("call_id") or ""))
    return (str(item.get("role") or item.get("type") or ""), str(item.get("call_id") or ""))


def _fake_runtime(*, validate_call_id=None):
    recorded: list[tuple[str, tuple, dict]] = []
    return SimpleNamespace(
        recorded=recorded,
        _responses_tool_output=lambda execution: execution.cleaned_result,
        Message=lambda *args, **kwargs: recorded.append(("message", args, kwargs)),
        RuntimeInstruction=lambda *args, **kwargs: recorded.append(("instruction", args, kwargs)),
        _build_non_retryable_tool_warning=build_non_retryable_tool_warning,
        _validate_responses_followup_call_id=(
            validate_call_id if callable(validate_call_id) else (lambda _call_id: None)
        ),
    )


def _image_part(label: str, b64: str, **extra) -> dict:
    return {"base64": b64, "path": "", "mime_type": "image/png", "label": label, **extra}


@pytest.mark.parametrize("order", ["image_then_text", "text_then_image"])
def test_followup_orders_all_function_call_outputs_before_standalone_images(order: str):
    inspect_exec = ToolCallExecution(
        func_name="inspect_region",
        call_id="call_00_inspect",
        cleaned_result='{"status":"success","kind":"computer_use_roi"}',
        images=(_image_part("ROI crop", "QUFB"),),
    )
    skill_exec = ToolCallExecution(
        func_name="activate_skill",
        call_id="call_01_skill",
        cleaned_result='{"status":"success","skill":"computer-use"}',
        images=(),
    )
    executions = [inspect_exec, skill_exec] if order == "image_then_text" else [skill_exec, inspect_exec]

    runtime = _fake_runtime()
    followup = build_responses_followup_items(runtime, executions)

    assert [item_signature(item) for item in followup] == [
        ("function_call_output", executions[0].call_id),
        ("function_call_output", executions[1].call_id),
        ("user", ""),
    ]
    assert followup[2]["type"] == "message"
    assert followup[2]["content"] == [
        {"type": "input_text", "text": "ROI crop"},
        {"type": "input_image", "image_url": "data:image/png;base64,QUFB"},
    ]
    assert [
        (kind, args[0], kwargs["tool_call_id"], kwargs["name"], args[1])
        for kind, args, kwargs in runtime.recorded
    ] == [
        ("message", "tool", execution.call_id, execution.func_name, execution.cleaned_result)
        for execution in executions
    ]


def test_followup_preserves_multi_tool_multi_image_order():
    executions = [
        ToolCallExecution(
            func_name="capture_a",
            call_id="call_a",
            cleaned_result='{"status":"success","tool":"a"}',
            images=(_image_part("A-1", "QTE="), _image_part("A-2", "QTI=")),
        ),
        ToolCallExecution(
            func_name="read_text",
            call_id="call_b",
            cleaned_result='{"status":"success","tool":"b"}',
            images=(),
        ),
        ToolCallExecution(
            func_name="capture_c",
            call_id="call_c",
            cleaned_result='{"status":"success","tool":"c"}',
            images=(
                {"base64": "", "path": "", "mime_type": "image/png"},
                _image_part("C-1", "QzE="),
                _image_part("C-2", "QzI="),
            ),
        ),
    ]

    followup = build_responses_followup_items(_fake_runtime(), executions)

    assert [item_signature(item) for item in followup] == [
        ("function_call_output", "call_a"),
        ("function_call_output", "call_b"),
        ("function_call_output", "call_c"),
        ("user", ""),
        ("user", ""),
        ("user", ""),
        ("user", ""),
    ]
    assert [
        (item["content"][0]["text"], item["content"][1]["image_url"])
        for item in followup[3:]
    ] == [
        ("A-1", "data:image/png;base64,QTE="),
        ("A-2", "data:image/png;base64,QTI="),
        ("C-1", "data:image/png;base64,QzE="),
        ("C-2", "data:image/png;base64,QzI="),
    ]


def test_followup_preserves_embedded_tool_output_images_and_defers_standalone_images():
    executions = [
        ToolCallExecution(
            func_name="view_image",
            call_id="call_embedded",
            cleaned_result='{"status":"success","kind":"local_image"}',
            images=(_image_part("Embedded", "RU1C", placement="tool_output", detail="high"),),
        ),
        ToolCallExecution(
            func_name="mixed_tool",
            call_id="call_mixed",
            cleaned_result='{"status":"success","kind":"mixed"}',
            images=(
                _image_part("Mixed embedded", "TUVN", placement="tool_output", detail="original"),
                _image_part("Mixed standalone", "TVNU"),
            ),
        ),
        ToolCallExecution(
            func_name="activate_skill",
            call_id="call_text",
            cleaned_result='{"status":"success"}',
            images=(),
        ),
    ]

    followup = build_responses_followup_items(_fake_runtime(), executions)

    assert [item_signature(item) for item in followup] == [
        ("function_call_output", "call_embedded"),
        ("function_call_output", "call_mixed"),
        ("function_call_output", "call_text"),
        ("user", ""),
    ]
    assert followup[0]["output"] == [
        {"type": "input_text", "text": '{"status":"success","kind":"local_image"}'},
        {"type": "input_image", "image_url": "data:image/png;base64,RU1C", "detail": "high"},
    ]
    assert followup[1]["output"] == [
        {"type": "input_text", "text": '{"status":"success","kind":"mixed"}'},
        {"type": "input_image", "image_url": "data:image/png;base64,TUVN", "detail": "original"},
    ]
    assert followup[2]["output"] == '{"status":"success"}'
    assert followup[3]["content"] == [
        {"type": "input_text", "text": "Mixed standalone"},
        {"type": "input_image", "image_url": "data:image/png;base64,TVNU"},
    ]


def test_followup_emits_non_retryable_warnings_after_all_batch_tool_messages():
    executions = [
        ToolCallExecution(
            func_name="inspect_region",
            call_id="call_blocked",
            cleaned_result='{"status":"blocked","error":"window locked"}',
            images=(_image_part("Blocked view", "QkxL"),),
        ),
        ToolCallExecution(
            func_name="activate_skill",
            call_id="call_ok",
            cleaned_result='{"status":"success"}',
            images=(),
        ),
    ]

    runtime = _fake_runtime()
    followup = build_responses_followup_items(runtime, executions)

    assert [item_signature(item) for item in followup] == [
        ("function_call_output", "call_blocked"),
        ("function_call_output", "call_ok"),
        ("user", ""),
    ]
    assert [kind for kind, _args, _kwargs in runtime.recorded] == ["message", "message", "instruction"]
    assert runtime.recorded[0][2] == {"tool_call_id": "call_blocked", "name": "inspect_region"}
    assert runtime.recorded[1][2] == {"tool_call_id": "call_ok", "name": "activate_skill"}
    assert "Tool inspect_region returned a non-retryable result (blocked)." in runtime.recorded[2][1][0]


@pytest.mark.parametrize("order", ["blocked_then_invalid", "invalid_then_blocked"])
@pytest.mark.parametrize("placement", [None, "tool_output"])
def test_image_serialization_failure_preserves_batch_receipts_and_warnings(order: str, placement: str | None):
    blocked = ToolCallExecution(
        func_name="read_only",
        call_id="A",
        cleaned_result='{"status":"permission_denied","retryable":false}',
    )
    extra = {"placement": placement} if placement else {}
    invalid = ToolCallExecution(
        func_name="bad_image",
        call_id="C",
        cleaned_result='{"status":"success"}',
        images=({"base64": "AAAA", "detail": "invalid", **extra},),
    )
    batch = [blocked, invalid] if order == "blocked_then_invalid" else [invalid, blocked]
    expected_warning = build_non_retryable_tool_warning(blocked.func_name, blocked.cleaned_result)

    runtime = _fake_runtime()
    with pytest.raises(ValueError, match="Tool image detail must be high or original"):
        build_responses_followup_items(runtime, batch)

    assert [
        (kind, args[0], kwargs.get("tool_call_id")) if kind == "message" else (kind, args[0])
        for kind, args, kwargs in runtime.recorded
    ] == [
        ("message", "tool", batch[0].call_id),
        ("message", "tool", batch[1].call_id),
        ("instruction", expected_warning),
    ]


def test_followup_propagates_validation_and_image_errors():
    with pytest.raises(ValueError, match="requires a call ID"):
        build_responses_followup_items(
            _fake_runtime(),
            [
                ToolCallExecution(
                    func_name="view_image",
                    call_id="",
                    cleaned_result="{}",
                    images=(_image_part("No call id", "QUFB", placement="tool_output"),),
                )
            ],
        )

    openai_agent = OpenAIAgent.__new__(OpenAIAgent)
    openai_runtime = _fake_runtime(validate_call_id=openai_agent._validate_responses_followup_call_id)
    with pytest.raises(ValueError, match="cannot use an output item id"):
        build_responses_followup_items(
            openai_runtime,
            [ToolCallExecution(func_name="inspect_region", call_id="fc_invalid_item_id", cleaned_result="{}")],
        )

    with pytest.raises(ValueError, match="no image data"):
        build_responses_followup_items(
            _fake_runtime(),
            [
                ToolCallExecution(
                    func_name="view_image",
                    call_id="call_empty_embedded",
                    cleaned_result="{}",
                    images=({"placement": "tool_output", "base64": "", "path": ""},),
                )
            ],
        )

    with pytest.raises(ValueError, match="detail must be high or original"):
        build_responses_followup_items(
            _fake_runtime(),
            [
                ToolCallExecution(
                    func_name="view_image",
                    call_id="call_bad_embedded_detail",
                    cleaned_result="{}",
                    images=(_image_part("Bad detail", "QUFB", placement="tool_output", detail="low"),),
                )
            ],
        )

    with pytest.raises(ValueError, match="detail must be high or original"):
        build_responses_followup_items(
            _fake_runtime(),
            [
                ToolCallExecution(
                    func_name="inspect_region",
                    call_id="call_bad_standalone_detail",
                    cleaned_result="{}",
                    images=(_image_part("Bad detail", "QUFB", detail="low"),),
                )
            ],
        )


def test_batch_transient_overlays_native_and_standalone_items_only_for_matching_batch():
    runtime = _fake_runtime()
    executions = [
        ToolCallExecution(
            func_name="view_image",
            call_id="call_a",
            cleaned_result='{"status":"success","kind":"local_image"}',
            images=(_image_part("Native", "TkFU", placement="tool_output", detail="original"),),
        ),
        ToolCallExecution(
            func_name="inspect_region",
            call_id="call_b",
            cleaned_result='{"status":"permission_denied","error":"RAW_SECRET_ERROR","retryable":false}',
            images=(_image_part("ROI", "Uk9J"),),
        ),
    ]
    followup = build_responses_followup_items(runtime, executions)
    notice = {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "stream failed"}]}
    followup_with_notice = [*followup, notice]
    transient = build_responses_batch_transient(
        runtime,
        executions=executions,
        followup_items=followup_with_notice,
        recovered=SimpleNamespace(notice=notice),
    )

    assert len(transient.warning_items) == 1
    warning_text = transient.warning_items[0]["content"][0]["text"]
    assert "Tool inspect_region returned a non-retryable result (permission_denied)." in warning_text
    assert "RAW_SECRET_ERROR" not in warning_text

    rebuilt_matching = [
        {"type": "function_call", "call_id": "call_a", "name": "view_image", "arguments": "{}"},
        {"type": "function_call", "call_id": "call_b", "name": "inspect_region", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "call_a", "output": executions[0].cleaned_result},
        {"type": "function_call_output", "call_id": "call_b", "output": executions[1].cleaned_result},
        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "gate prompt"}]},
    ]
    overlaid = apply_responses_batch_transient(rebuilt_matching, transient)
    assert [item_signature(item) for item in overlaid] == [
        ("function_call", "call_a"),
        ("function_call", "call_b"),
        ("function_call_output", "call_a"),
        ("function_call_output", "call_b"),
        ("user", ""),
        ("developer", ""),
        ("developer", ""),
    ]
    assert overlaid[2]["output"][1] == {
        "type": "input_image",
        "image_url": "data:image/png;base64,TkFU",
        "detail": "original",
    }
    assert overlaid[4]["content"][1]["image_url"] == "data:image/png;base64,Uk9J"
    assert overlaid[5] == notice

    rebuilt_other_batch = [
        {"type": "function_call", "call_id": "call_other", "name": "other", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "call_other", "output": "{}"},
    ]
    assert apply_responses_batch_transient(rebuilt_other_batch, transient) == rebuilt_other_batch
