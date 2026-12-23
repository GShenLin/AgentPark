"""Offline regressions for maintenance gate ownership and warning rewrite protection."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.base_memory import BaseMemory
from src.tool.tool_call_protocol import ToolCallExecution
from src.tool.tool_tasks import tool_task_scope
from tests.test_responses_batch_identity_and_compaction import (
    ALWAYS_POLICY,
    NEW_WARNING,
    OLD_WARNING,
    ORDINARY_POLICY,
    _blocked,
    _make_agent,
)
from tests.test_tool_task_context_compaction import (
    _build_agent,
    _chat_call,
    _checkpoint,
    _extract_runtime_tool_tasks_payloads,
    _resp_call,
    _resp_text,
)

RETRY_PREFIX_DEV = "[Tool Context Compaction Retry] Independent instruction"
RETRY_PREFIX_USER = "[Tool Context Compaction Retry] Real user message"
INJECTED_WARNING_EDIT = "NOT_A_RUNTIME_WARNING_EDIT"


@pytest.mark.parametrize("memory", [False, True])
@pytest.mark.parametrize("mode", ["session_reuse", "tool_mixed", "tool_prefix", "tool_rewrite_mixed", "tool_rewrite_only"])
def test_maintenance_gate_ownership_and_warning_rewrite_protection(tmp_path: Path, memory: bool, mode: str):
    is_session = mode == "session_reuse"
    agent = _make_agent(tmp_path, memory=memory, gate="session" if is_session else "tool")
    rt = agent._create_responses_runtime()
    if is_session:
        agent.Message("user", "older request", persist=False)
        agent.Message("assistant", None, persist=False, tool_calls=[{"id": "old_id", "type": "function", "function": {"name": "check", "arguments": '{"which":"old"}'}}])
        rt._build_responses_followup_items([ToolCallExecution("check", "old_id", _blocked("old", 22000))])
        agent.Message("user", "current request", persist=False)
        agent.RuntimeInstruction(ORDINARY_POLICY)
        agent.Message("assistant", None, persist=False, tool_calls=[{"id": "kept_id", "type": "function", "function": {"name": "check", "arguments": '{"which":"new"}'}}])
        rt._build_responses_followup_items([ToolCallExecution("check", "kept_id", _blocked("new"))])
    else:
        agent._tool_context_compaction_window_state().add_tool_executions(29)
        agent.Message("user", RETRY_PREFIX_USER if mode == "tool_prefix" else "work", persist=False)
        agent.RuntimeInstruction(ORDINARY_POLICY)
        if mode == "tool_mixed":
            agent.Message("assistant", None, persist=False, tool_calls=[{"id": "earlier_id", "type": "function", "function": {"name": "check", "arguments": '{"which":"old"}'}}])
            rt._build_responses_followup_items([ToolCallExecution("check", "earlier_id", _blocked("old"))])
        if mode == "tool_prefix":
            agent.RuntimeInstruction(RETRY_PREFIX_DEV)
        agent.tools.function_map.update(check=lambda which: _blocked(which), add_node_memory_note=lambda which: _blocked(which))

    requests: list[dict] = []

    def stream(**kwargs):
        payload = json.loads(kwargs["payload_json"])
        requests.append(payload)
        step = len(requests)
        tools = [t["name"] for t in payload.get("tools", [])]
        if is_session:
            if step == 1:
                summary = _checkpoint("Compacted older turn.", "Keep current receipt.")
                summary["critical_context"] = summary.pop("avoid_repeating")
                response = _resp_call("maint", "kept_id", tools[0], {"reason": "older turn", "summary": summary})
            else:
                response = _resp_text("done", "ok")
        elif step == 1:
            response = _resp_call("work", "business_id", "check", {"which": "new"})
            if mode == "tool_mixed":
                response["output"].extend(_resp_call("work", "second_id", "add_node_memory_note", {"which": "old"})["output"])
        elif step == 2:
            opts: dict = {"action": "replace", "reason": "compact", "summary": _checkpoint("Checked.", "Continue.")}
            by_id = {k: agent.messages[i] for k, i in agent._tool_context_compaction_candidate_map.items()}
            warning_id = next((k for k, m in by_id.items() if NEW_WARNING in str(m.get("content"))), None)
            receipt_id = next(k for k, m in by_id.items() if m.get("role") == "tool")
            if mode == "tool_rewrite_mixed":
                opts.update(action="patch", rewrites=[{"message_id": receipt_id, "content": "blocked"}, {"message_id": warning_id, "content": INJECTED_WARNING_EDIT}])
            elif mode == "tool_rewrite_only":
                opts.update(action="patch", rewrites=[{"message_id": warning_id, "content": INJECTED_WARNING_EDIT}])
            response = _resp_call("maint", "business_id", tools[0], opts)
        elif step == 3 and mode == "tool_rewrite_only":
            assert tools == ["compact_tool_context"]
            by_id = {k: agent.messages[i] for k, i in agent._tool_context_compaction_candidate_map.items()}
            receipt_id = next(k for k, m in by_id.items() if m.get("role") == "tool")
            response = _resp_call(
                "maint-retry",
                "retry_id",
                tools[0],
                {"action": "patch", "reason": "valid retry", "summary": _checkpoint("Checked.", "Continue."), "rewrites": [{"message_id": receipt_id, "content": "blocked"}]},
            )
        else:
            response = _resp_text("done", "ok")
        for j, item in enumerate(response["output"]):
            if item["type"] == "function_call":
                item["id"] = f"item_{step}_{j}"
                yield json.dumps({"type": "response.output_item.done", "item": item, "output_index": j})
        yield json.dumps({"type": "response.completed", "response": response})

    agent._curl_post_sse_data_lines = stream
    with tool_task_scope(agent):
        assert agent._send_via_responses(
            messages=agent._get_messages_with_memory(), active_tools=[], run_tools=True, reasoning_effort="",
        ) == "ok"

    final_items = requests[-1]["input"]
    final_dev = json.dumps([i for i in final_items if i.get("role") == "developer"])
    final_user = json.dumps([i for i in final_items if i.get("role") == "user"])
    calls = [i["call_id"] for i in final_items if i["type"] == "function_call"]
    receipts = [i["call_id"] for i in final_items if i["type"] == "function_call_output"]
    assert calls == receipts
    assert final_dev.count(ALWAYS_POLICY) == 1 and final_dev.count(ORDINARY_POLICY) == 1
    assert len(_extract_runtime_tool_tasks_payloads(final_items)) == 1
    assert INJECTED_WARNING_EDIT not in final_dev
    if is_session:
        assert calls == ["kept_id"] and final_dev.count(NEW_WARNING) == 1 and final_dev.count(OLD_WARNING) == 0
    elif mode == "tool_mixed":
        assert calls == ["business_id", "second_id"] and final_dev.count(NEW_WARNING) == 1 and final_dev.count(OLD_WARNING) == 1
    elif mode == "tool_prefix":
        assert calls == [] and final_dev.count(RETRY_PREFIX_DEV) == 1 and final_user.count(RETRY_PREFIX_USER) == 1
    else:
        assert calls == ["business_id"] and final_dev.count(NEW_WARNING) == 1


@pytest.mark.parametrize("memory", [False, True])
@pytest.mark.parametrize("mode", ["session_reuse", "tool_mixed"])
def test_chat_completions_maintenance_preserves_reused_id_and_mixed_batches(tmp_path: Path, memory: bool, mode: str):
    is_session = mode == "session_reuse"
    agent = _build_agent(responses_api=False, tool_calls_limit=1)
    agent.internal_memory_enabled = memory
    agent.memory = BaseMemory("offline", memory_file_path=str(tmp_path / "mem.md"))
    agent.config.update(
        toolContextCompactionEnabled=not is_session,
        toolExecutionTimeoutSec=10,
        sessionContextCompactionEnabled=is_session,
        modelContextWindowTokens=5000,
        sessionContextCompactionThresholdPercent=80,
        sessionContextCompactionRetainPercent=16,
    )
    if is_session:
        agent.Message("assistant", None, persist=False, tool_calls=_chat_call("older_id", "check", {"which": "old"})["choices"][0]["message"]["tool_calls"])
        agent._append_tool_execution_messages_then_warnings([ToolCallExecution("check", "older_id", _blocked("old", 22000))])
        agent.Message("user", "current request", persist=False)
        agent.Message("assistant", None, persist=False, tool_calls=_chat_call("kept_id", "check", {"which": "new"})["choices"][0]["message"]["tool_calls"])
        agent._append_tool_execution_messages_then_warnings([ToolCallExecution("check", "kept_id", _blocked("new"))])
    else:
        agent.Message("assistant", None, persist=False, tool_calls=_chat_call("earlier_id", "check", {"which": "old"})["choices"][0]["message"]["tool_calls"])
        agent._append_tool_execution_messages_then_warnings([ToolCallExecution("check", "earlier_id", _blocked("old"))])
    agent.RuntimeInstruction(ORDINARY_POLICY)
    agent.tools.function_map.update(check=lambda which: _blocked(which), add_node_memory_note=lambda which: _blocked(which))
    requests: list[list[dict]] = []

    def fake_post(**kwargs):
        payload = json.loads(kwargs["payload_json"])
        requests.append(payload["messages"])
        step = len(requests)
        if not is_session and step == 1:
            resp = _chat_call("work_id", "check", {"which": "new"})
            resp["choices"][0]["message"]["tool_calls"].extend(
                _chat_call("second_id", "add_node_memory_note", {"which": "old"})["choices"][0]["message"]["tool_calls"]
            )
            return resp
        if step == (1 if is_session else 2):
            name = "compact_session_context" if is_session else "compact_tool_context"
            opts: dict = {"reason": "older records", "summary": _checkpoint("Checked.", "Continue.")}
            if is_session:
                opts["summary"]["critical_context"] = opts["summary"].pop("avoid_repeating")
            else:
                opts["action"] = "replace"
            return _chat_call("kept_id" if is_session else "other_id", name, opts)
        return {"choices": [{"message": {"role": "assistant", "content": "done"}}]}

    agent._curl_post_json_once = fake_post
    with tool_task_scope(agent):
        assert agent.Send(run_tools=True, mode="chat", stream=False) == "done"

    final_msgs = requests[-1]
    calls = [c["id"] for m in final_msgs for c in m.get("tool_calls", [])]
    receipts = [m["tool_call_id"] for m in final_msgs if m.get("role") == "tool"]
    assert calls == receipts == (["kept_id"] if is_session else ["work_id", "second_id"])
