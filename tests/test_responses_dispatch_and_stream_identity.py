"""Offline regressions for frozen dispatch identity and duplicate/conflicting stream events."""
from __future__ import annotations

from copy import deepcopy
from itertools import product
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from src.providers.provider_message_policy import TOOL_BATCH_ID_FIELD, TOOL_RECEIPT_ID_FIELD
from src.tool.tool_tasks import tool_task_scope
from tests.test_responses_batch_identity_and_compaction import (
    NATIVE_URL,
    ROI_URL,
    _make_agent,
)
from tests.test_tool_task_context_compaction import _resp_text

RECOVERY_NOTICE = "response stream failed"
TRAILING_POLICY = "Independent trailing instruction 459C"
UPSTREAM_TEXT = "Upstream failure text 459C"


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


@pytest.mark.parametrize("memory", [False, True])
@pytest.mark.parametrize(
    "mode",
    [
        "control",
        "tail",
        "excluded",
        "rewritten_output",
        "changed_args",
        "removed",
        "missing_output",
        "partial",
        "renamed_receipt",
    ],
)
def test_recovery_wait_mutations_never_misattach_transient_items(tmp_path: Path, memory: bool, mode: str):
    agent = _make_agent(tmp_path, memory=memory, gate="tool")
    agent.config.update(maxRetries=1)
    agent._tool_context_compaction_window_state().add_tool_executions(26)
    agent.Message("user", "the task", persist=False)
    ran, waits, requests, original = [], [], [], []
    agent.tools.function_map.update(
        native=lambda target: ran.append(("native", target)) or _local_image("TkFU" if target == "current" else "T0xE"),
        roi=lambda target: ran.append(("roi", target)) or _roi_image("Uk9J" if target == "current" else "T0xE"),
    )

    def wait(delay, _cancel):
        waits.append(delay)
        original.extend(deepcopy(agent.messages[:-3]))
        batch = agent.messages[-3:]
        if mode == "removed":
            del agent.messages[-3:]
        elif mode == "missing_output":
            agent.messages.pop()
        elif mode == "excluded":
            for msg in batch:
                msg["context_policy"] = "exclude"
        elif mode == "changed_args":
            for item in batch[0]["tool_calls"]:
                item["function"]["arguments"] = json.dumps({"target": "substituted"})
        elif mode == "renamed_receipt":
            batch[1]["name"] = "different"
        elif mode == "rewritten_output":
            batch[1]["content"] = "changed output"
        elif mode == "tail":
            agent.messages.append({"role": "developer", "content": TRAILING_POLICY})
        elif mode == "partial":
            batch[0]["tool_calls"].pop()
            agent.messages.pop()

    def stream(**kwargs):
        payload = json.loads(kwargs["payload_json"])
        wire = json.dumps(payload)
        assert TOOL_BATCH_ID_FIELD not in wire and TOOL_RECEIPT_ID_FIELD not in wire and UPSTREAM_TEXT not in wire
        requests.append(payload)
        step = len(requests)
        if step <= 2:
            target = "older" if step == 1 else "current"
            items = [
                {
                    "type": "function_call",
                    "id": f"item_{step}_{j}",
                    "call_id": cid,
                    "name": name,
                    "arguments": json.dumps({"target": target}),
                    "status": "completed",
                }
                for j, (name, cid) in enumerate((("native", "call_a"), ("roi", "call_b")))
            ]
            for j, item in enumerate(items):
                yield json.dumps({"type": "response.output_item.done", "item": item, "output_index": j})
            if step == 2:
                yield json.dumps(
                    {
                        "type": "response.failed",
                        "response": {"id": "fail", "error": {"code": "server_is_overloaded", "message": UPSTREAM_TEXT}},
                    }
                )
                return
            response = {"id": "first", "status": "completed", "output": items}
        else:
            assert [tool["name"] for tool in payload["tools"]] == ["compact_tool_context"]
            response = _resp_text("done", "ok")
        yield json.dumps({"type": "response.completed", "response": response})

    agent._curl_post_sse_data_lines = stream
    with tool_task_scope(agent), patch("src.providers.model_recovery.sleep_with_cancel", side_effect=wait), patch(
        "src.providers.sse_debug.get_memories_root", return_value=str(tmp_path)
    ):
        outcome = agent._send_via_responses(
            messages=agent._get_messages_with_memory(), active_tools=[], run_tools=True, reasoning_effort="",
        )
    assert outcome == "ok" and len(requests) == 3 and waits == [5]
    assert sorted(ran) == sorted(product(("native", "roi"), ("older", "current")))
    assert agent.messages[: len(original)] == original

    targets, attachments = [], {}
    items = requests[2]["input"]
    for item in items:
        text = json.dumps(item)
        if item["type"] == "function_call":
            targets.append(json.loads(item["arguments"])["target"])
        for key, marker in (
            ("native", NATIVE_URL),
            ("roi", ROI_URL),
            ("recovery", RECOVERY_NOTICE),
            ("older", "data:image/png;base64,T0xE"),
        ):
            if marker in text:
                attachments.setdefault(key, []).extend([targets[-1] if targets else "none"] * text.count(marker))
    expected = {key: ["current"] for key in ("native", "roi", "recovery")} if mode in {"control", "tail"} else {}
    assert attachments == expected
    assert json.dumps(items).count(TRAILING_POLICY) == int(mode == "tail")


@pytest.mark.parametrize(
    ("memory", "gate", "mode", "failed_stream"),
    [
        *[(mem, gate, mode, True) for mem, gate, mode in product((False, True), ("explicit", "tool"), ("control", "duplicate", "conflict"))],
        (False, "explicit", "duplicate", False),
        (False, "explicit", "conflict", False),
    ],
)
def test_duplicate_and_conflicting_stream_done_events(
    tmp_path: Path, memory: bool, gate: str, mode: str, failed_stream: bool,
):
    agent = _make_agent(tmp_path, memory=memory, gate=gate)
    agent.events = []
    agent.tool_event_callback = agent.events.append
    agent.config.update(maxRetries=1)
    if gate == "tool":
        agent._tool_context_compaction_window_state().add_tool_executions(29)
    agent.Message("user", "work", persist=False)
    ran, requests = [], []
    agent.tools.function_map["inspect_target"] = lambda target: ran.append(target) or _local_image("TkFU")

    def stream(**kwargs):
        payload = json.loads(kwargs["payload_json"])
        requests.append(payload)
        if len(requests) == 1:
            labels = ["actual"]
            if mode == "duplicate":
                labels.append("actual")
            elif mode == "conflict":
                labels.append("other")
            emitted = []
            for label in labels:
                item = {
                    "type": "function_call",
                    "id": "item_one",
                    "call_id": "call_one",
                    "name": "inspect_target",
                    "arguments": json.dumps({"target": label}),
                    "status": "completed",
                }
                emitted.append(item)
                yield json.dumps({"type": "response.output_item.done", "item": item, "output_index": 0})
            if failed_stream:
                yield json.dumps(
                    {
                        "type": "response.failed",
                        "response": {"id": "failed", "error": {"code": "server_is_overloaded", "message": UPSTREAM_TEXT}},
                    }
                )
                return
            yield json.dumps({"type": "response.completed", "response": {"id": "r1", "status": "completed", "output": emitted}})
            return
        yield json.dumps({"type": "response.completed", "response": _resp_text("done", "ok")})

    agent._curl_post_sse_data_lines = stream
    with tool_task_scope(agent), patch("src.providers.model_recovery.sleep_with_cancel") as pause, patch(
        "src.providers.sse_debug.get_memories_root", return_value=str(tmp_path)
    ):
        if mode == "conflict":
            with pytest.raises(RuntimeError, match="Conflicting duplicate function_call events"):
                agent._send_via_responses(
                    messages=agent._get_messages_with_memory(), active_tools=[], run_tools=True, reasoning_effort="",
                )
            assert len(requests) == 1
            assert any(e.get("stage") == "openai_responses_stream_call_conflict" for e in agent.events)
        else:
            out = agent._send_via_responses(
                messages=agent._get_messages_with_memory(), active_tools=[], run_tools=True, reasoning_effort="",
            )
            assert out == "ok" and len(requests) == 2
            items = requests[1]["input"]
            assert [json.loads(i["arguments"])["target"] for i in items if i["type"] == "function_call"] == ["actual"]
            assert [i["call_id"] for i in items if i["type"] == "function_call_output"] == ["call_one"]
            assert json.dumps(items).count(NATIVE_URL) == 1
            assert json.dumps(items).count(RECOVERY_NOTICE) == int(failed_stream)
            assert [c.args[0] for c in pause.call_args_list] == ([5] if failed_stream else [])

    history = [json.loads(c["function"]["arguments"])["target"] for m in agent.messages for c in m.get("tool_calls", [])]
    hist_outputs = [m.get("tool_call_id") for m in agent.messages if m.get("role") == "tool"]
    assert ran == history == ["actual"] and hist_outputs == ["call_one"]
