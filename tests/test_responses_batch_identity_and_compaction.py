"""Offline regressions for per-batch runtime identity, reused call IDs, warning lifecycle, and ordering."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.base_memory import BaseMemory
from src.providers.provider_message_policy import (
    MESSAGE_KIND_FIELD,
    MID_TURN_USER_INPUT_KIND,
    TOOL_BATCH_ID_FIELD,
    TOOL_RECEIPT_ID_FIELD,
)
from src.providers.responses_batch_transient import (
    build_responses_batch_transient,
    rebuild_responses_input_with_transient,
)
from src.tool.tool_call_protocol import ToolCallExecution
from src.tool.tool_tasks import tool_task_scope
from tests.test_deepseek_chat_runtime import _build_deepseek_agent
from tests.test_tool_task_context_compaction import (
    _build_agent,
    _chat_call,
    _checkpoint,
    _extract_runtime_tool_tasks_payloads,
    _resp_call,
    _resp_text,
)

NATIVE_URL = "data:image/png;base64,TkFU"
ROI_URL = "data:image/png;base64,Uk9J"
NOTICE_TEXT = "NOTICE_IDENTITY_TEST"
ORDINARY_POLICY = "Tool policy discusses a non-retryable result. Keep policy marker INDEPENDENT."
ALWAYS_POLICY = "PERSISTENT_POLICY_MARKER"
OLD_WARNING = "non-retryable result (locked)"
NEW_WARNING = "non-retryable result (permission_denied)"


def _make_agent(tmp_path: Path, *, memory: bool, gate: str):
    agent = _build_deepseek_agent()
    del agent._get_messages_with_memory
    agent.internal_memory_enabled = memory
    agent.memory = BaseMemory("offline", memory_file_path=str(tmp_path / "mem.md"))
    agent.config.update(
        responsesApi=True,
        responsesReplayReasoningItems=False,
        toolExecutionTimeoutSec=10,
        sessionContextCompactionEnabled=gate == "session",
        modelContextWindowTokens=5000,
        sessionContextCompactionThresholdPercent=80,
        sessionContextCompactionRetainPercent=16,
        toolContextCompactionEnabled=gate == "tool",
        toolContextCompactionEveryToolCalls=30,
        toolContextCompactionInputTokens=200000,
    )
    agent.messages = []
    agent.RuntimeInstruction(ALWAYS_POLICY)
    return agent


def _blocked(which: str, padding: int = 0) -> str:
    return json.dumps(
        {
            "status": "locked" if which == "old" else "permission_denied",
            "retryable": False,
            "error": which + ("." * padding),
        }
    )


def _record_exchange(agent, label: str):
    ids = ["call_a", "call_b"]
    names = ["native", "roi"]
    output = "same submitted text"
    agent.Message(
        "assistant",
        None,
        persist=False,
        tool_calls=[
            {"type": "function", "id": cid, "function": {"name": name, "arguments": json.dumps({"target": label})}}
            for name, cid in zip(names, ids)
        ],
    )
    executions = [
        ToolCallExecution(
            names[0], ids[0], output, ({"placement": "tool_output", "base64": "TkFU", "detail": "original"},)
        ),
        ToolCallExecution(names[1], ids[1], output, ({"base64": "Uk9J"},)),
    ]
    return executions, agent._create_responses_runtime()._build_responses_followup_items(executions)


def _deliver(agent, reply, expected_count: int) -> list[dict]:
    payloads: list[dict] = []

    def stream(**kwargs):
        payload = json.loads(kwargs["payload_json"])
        payloads.append(payload)
        assert len(payloads) <= expected_count
        response = reply(len(payloads), [tool["name"] for tool in payload.get("tools", [])])
        for item in response["output"]:
            if item["type"] == "function_call":
                item["id"] = f"synthetic_item_{len(payloads)}"
                yield json.dumps({"type": "response.output_item.done", "item": item})
        yield json.dumps({"type": "response.completed", "response": response})

    agent._curl_post_sse_data_lines = stream
    with tool_task_scope(agent):
        outcome = agent._send_via_responses(
            messages=agent._get_messages_with_memory(),
            active_tools=[],
            run_tools=True,
            reasoning_effort="",
        )
    assert outcome == "ok" and len(payloads) == expected_count
    for payload in payloads:
        wire = json.dumps(payload)
        assert TOOL_BATCH_ID_FIELD not in wire
        assert TOOL_RECEIPT_ID_FIELD not in wire
    return payloads


def _summary(payload: dict) -> dict:
    data = payload["input"]
    dev = json.dumps([item for item in data if item.get("role") == "developer"])
    return {
        "calls": [json.loads(item["arguments"]).get("which") for item in data if item["type"] == "function_call"],
        "outputs": [item["call_id"] for item in data if item["type"] == "function_call_output"],
        "old": dev.count(OLD_WARNING),
        "new": dev.count(NEW_WARNING),
        "ordinary": dev.count(ORDINARY_POLICY),
        "other": dev.count(ALWAYS_POLICY),
        "tasks": len(_extract_runtime_tool_tasks_payloads(data)),
    }


@pytest.mark.parametrize("memory", [False, True])
@pytest.mark.parametrize(
    "mode",
    ["intact", "trailing_user", "rewritten", "excluded", "partial", "newer_names", "other_arguments"],
)
def test_rebuild_binds_transient_only_to_matching_execution_batch_not_older_history(
    tmp_path: Path, memory: bool, mode: str,
):
    agent = _make_agent(tmp_path, memory=memory, gate="session")
    agent.Message("user", "this request", persist=False)
    _record_exchange(agent, "older")
    boundary = len(agent.messages)
    executions, followup = _record_exchange(agent, "current")
    notice = {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": NOTICE_TEXT}]}
    runtime = agent._create_responses_runtime()
    batch = build_responses_batch_transient(
        runtime, executions=executions, followup_items=[*followup, notice], recovered=SimpleNamespace(notice=notice),
    )

    current = agent.messages[boundary:]
    if mode == "rewritten":
        current[1]["content"] = "rewritten text"
    elif mode == "excluded":
        for msg in current:
            msg["context_policy"] = "exclude"
    elif mode == "other_arguments":
        current[0]["tool_calls"][0]["function"]["arguments"] = '{"target": "other"}'
    elif mode == "partial":
        current[0]["tool_calls"].pop()
        agent.messages.pop()
    elif mode == "newer_names":
        current[0]["tool_calls"][1]["function"]["name"] = "other"
        current[2]["name"] = "other"
    elif mode == "trailing_user":
        agent.Message("user", "steer", persist=False, **{MESSAGE_KIND_FIELD: MID_TURN_USER_INPUT_KIND})

    snapshot = deepcopy(agent.messages)
    plain = runtime._build_responses_input(runtime._get_messages_with_memory())
    wire = rebuild_responses_input_with_transient(runtime, batch)
    assert agent.messages == snapshot

    attached_to: list[str | None] = []
    batch_target: str | None = None
    for item in wire:
        if item.get("type") == "function_call":
            batch_target = json.loads(item["arguments"])["target"]
        serialized = json.dumps(item)
        for token in (NATIVE_URL, ROI_URL, NOTICE_TEXT):
            if token in serialized:
                attached_to.append(batch_target)

    if mode in {"intact", "trailing_user"}:
        assert attached_to == ["current", "current", "current"]
        assert wire[:5] == plain[:5]
    else:
        assert wire == plain


@pytest.mark.parametrize("memory", [False, True])
@pytest.mark.parametrize("reuse", [False, True])
def test_session_compaction_keeps_new_warning_even_when_call_id_reused(tmp_path: Path, memory: bool, reuse: bool):
    agent = _make_agent(tmp_path, memory=memory, gate="session")
    rt = agent._create_responses_runtime()
    first_id = "call_same" if reuse else "call_old"
    agent.Message("user", "older", persist=False)
    agent.Message(
        "assistant", None, persist=False,
        tool_calls=[{"id": first_id, "type": "function", "function": {"name": "check", "arguments": '{"which":"old"}'}}],
    )
    rt._build_responses_followup_items([ToolCallExecution("check", first_id, _blocked("old", 22000))])
    agent.Message("user", "current", persist=False)
    agent.RuntimeInstruction(ORDINARY_POLICY)
    agent.Message(
        "assistant", None, persist=False,
        tool_calls=[{"id": "call_same", "type": "function", "function": {"name": "check", "arguments": '{"which":"new"}'}}],
    )
    rt._build_responses_followup_items([ToolCallExecution("check", "call_same", _blocked("new"))])

    def reply(no: int, tools: list[str]):
        if no == 1:
            assert tools == ["compact_session_context"]
            summary = _checkpoint("Compacted old turn.", "Keep new receipt.")
            summary["critical_context"] = summary.pop("avoid_repeating")
            return _resp_call("cp", "cp_session", tools[0], {"reason": "old prefix", "summary": summary})
        assert not tools
        return _resp_text("done", "ok")

    before_payload, after_payload = _deliver(agent, reply, 2)
    assert _summary(after_payload) == {
        "calls": ["new"], "outputs": ["call_same"], "old": 0, "new": 1, "ordinary": 1, "other": 1, "tasks": 1,
    }
    # When internal memory is enabled, the current turn's warning remains AFTER its receipt, not hoisted before it.
    for payload in (before_payload, after_payload):
        items = payload["input"]
        out_idx = next(i for i, it in enumerate(items) if it.get("type") == "function_call_output")
        warn_idx = next(i for i, it in enumerate(items) if NEW_WARNING in json.dumps(it))
        assert warn_idx > out_idx


@pytest.mark.parametrize("memory", [False, True])
@pytest.mark.parametrize(
    ("mode", "reuse_id"),
    [
        ("replace", False),
        ("delete", False),
        ("keep", False),
        ("lookalike", False),
        ("delete", True),
        ("keep", True),
    ],
)
def test_tool_compaction_scopes_exchanges_and_warnings_by_batch_identity(
    tmp_path: Path, memory: bool, mode: str, reuse_id: bool,
):
    agent = _make_agent(tmp_path, memory=memory, gate="tool")
    agent._tool_context_compaction_window_state().add_tool_executions(28)
    agent.Message("user", "current", persist=False)
    if mode == "lookalike":
        agent.RuntimeInstruction(ORDINARY_POLICY)
    ran: list[str] = []
    agent.tools.function_map["check"] = lambda which: ran.append(which) or _blocked(which)

    def reply(no: int, tools: list[str]):
        if no in (1, 2):
            assert not tools
            label = "old" if no == 1 else "new"
            cid = "call_same" if reuse_id else f"call_{label}"
            return _resp_call(f"resp_{label}", cid, "check", {"which": label})
        if no == 3:
            assert tools == ["compact_tool_context"]
            tool_ids = [
                mid for mid, idx in sorted(agent._tool_context_compaction_candidate_map.items(), key=lambda kv: kv[1])
                if agent.messages[idx].get("role") == "tool"
            ]
            assert len(tool_ids) == 2
            opts: dict = {"action": "replace", "reason": "older exchange", "summary": _checkpoint("Checked.", "Continue.")}
            if mode == "delete":
                opts.update(action="patch", delete_message_ids=[tool_ids[0]])
            elif mode == "keep":
                opts.update(keep_message_ids=[tool_ids[1]])
            return _resp_call("cp", "cp_tool", tools[0], opts)
        assert not tools
        return _resp_text("done", "ok")

    payloads = _deliver(agent, reply, 4)
    assert ran == ["old", "new"]
    expect_kept = mode in {"keep", "delete"}
    expected_cid = "call_same" if reuse_id else "call_new"
    assert _summary(payloads[-1]) == {
        "calls": ["new"] if expect_kept else [],
        "outputs": [expected_cid] if expect_kept else [],
        "old": 0,
        "new": int(expect_kept),
        "ordinary": int(mode == "lookalike"),
        "other": 1,
        "tasks": 1,
    }
    if expect_kept:
        statuses = [
            json.loads(item["output"])["status"]
            for item in payloads[-1]["input"]
            if item.get("type") == "function_call_output"
        ]
        assert statuses == ["permission_denied"]


def test_chat_completions_warning_compaction_and_multi_tool_atomicity():
    agent = _build_agent(responses_api=False, tool_calls_limit=2)
    agent.RuntimeInstruction(ORDINARY_POLICY)
    agent.tools.function_map["check"] = lambda which: _blocked(which)
    requests: list[list[dict]] = []

    def fake_post(**kwargs):
        req = json.loads(kwargs["payload_json"])
        requests.append(req["messages"])
        step = len(requests)
        if step == 1:
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {"id": "c_1", "type": "function", "function": {"name": "check", "arguments": '{"which":"old"}'}},
                                {"id": "c_2", "type": "function", "function": {"name": "check", "arguments": '{"which":"new"}'}},
                            ],
                        }
                    }
                ]
            }
        if step == 2:
            return _chat_call(
                "c_compact",
                "compact_tool_context",
                {"action": "replace", "reason": "compact batch", "summary": _checkpoint("Checked both.", "Done.")},
            )
        return {"choices": [{"message": {"role": "assistant", "content": "done"}}]}

    agent._curl_post_json_once = fake_post
    with tool_task_scope(agent):
        assert agent.Send(run_tools=True, mode="chat", stream=False) == "done"
    assert len(requests) == 3
    gate_wire = json.dumps(requests[1], ensure_ascii=False)
    post_wire = json.dumps(requests[2], ensure_ascii=False)
    assert OLD_WARNING in gate_wire and NEW_WARNING in gate_wire and ORDINARY_POLICY in gate_wire
    assert OLD_WARNING not in post_wire and NEW_WARNING not in post_wire
    assert ORDINARY_POLICY in post_wire
    assert TOOL_BATCH_ID_FIELD not in gate_wire and TOOL_RECEIPT_ID_FIELD not in gate_wire
