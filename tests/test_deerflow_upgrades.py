"""Tests for DeerFlow P0 & P1 upgrades (Items 1-5)."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
import pytest

from functions.file_read_tools import read_file
from functions.file_write_tools import write_file
from src.providers.finish_reason_guard import evaluate_finish_reason, extract_choice_finish_reason
from src.providers.tool_loop_guard import ToolLoopGuard
from src.providers.tool_turn_protocol import prepare_chat_completions_messages, repair_tool_turn_history
from src.providers.write_payload_elision import elide_superseded_write_payloads
from src.tool.base_tool import BaseTool
from src.tool.deferred_tool_search import DeferredToolRegistry, bind_deferred_tool_search
from src.tool.tool_call_protocol import ToolCallEnvelope, ToolCallExecution


def _call(cid: str, name: str, args: dict) -> ToolCallEnvelope:
    return ToolCallEnvelope(call_id=cid, name=name, arguments=args, arguments_json=json.dumps(args), provider="test")


def _exec(cid: str, name: str, *, status: str = "success", error: str = "", result: str = "{}") -> ToolCallExecution:
    return ToolCallExecution(func_name=name, call_id=cid, cleaned_result=result, images=(), status=status, error=error)


def test_repair_tool_turn_history_heals_dangling_orphans_and_bad_args():
    raw = [
        {"role": "tool", "tool_call_id": "orphan_top", "content": "stale"},
        {"role": "user", "content": "run"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "", "type": "function", "function": {"name": "read_file", "arguments": "{bad json"}},
                {"id": "c2", "type": "function", "function": {"name": "write_file", "arguments": '{"a": 1}'}},
            ],
        },
        {"role": "tool", "tool_call_id": "orphan_mid", "content": "wrong id"},
        {"role": "user", "content": "next turn after cancel"},
    ]
    repaired = repair_tool_turn_history(raw)
    # Must pass strict Chat Completions validation with zero ValueError!
    prepared = prepare_chat_completions_messages(repaired)
    assert [m["role"] for m in prepared] == ["user", "assistant", "tool", "tool", "user"]
    tc0 = prepared[1]["tool_calls"][0]
    assert tc0["id"].startswith("call_repair_")
    assert tc0["function"]["arguments"] == "{}"
    assert "interrupted" in prepared[2]["content"]
    assert prepared[3]["tool_call_id"] == "c2"
    # Input raw list was never mutated
    assert raw[0]["role"] == "tool"


def test_finish_reason_guard_blocks_truncated_and_safety_tool_calls():
    payload_len = {"choices": [{"finish_reason": "length", "message": {"content": "", "tool_calls": [{"id": "1"}]}}]}
    dec_len = evaluate_finish_reason(extract_choice_finish_reason(payload_len), has_tool_calls=True, content_text="")
    assert dec_len.suppress_tools is True
    assert dec_len.stop_reason == "model_length_capped"
    assert "maximum output token limit" in dec_len.fallback_text

    payload_refusal = {"stop_reason": "refusal", "content": []}
    dec_ref = evaluate_finish_reason(extract_choice_finish_reason(payload_refusal), has_tool_calls=False, content_text="")
    assert dec_ref.suppress_tools is True
    assert dec_ref.stop_reason == "safety_capped"
    assert dec_ref.fallback_text

    dec_ok = evaluate_finish_reason("tool_calls", has_tool_calls=True, content_text="")
    assert dec_ok.suppress_tools is False


def test_general_tool_loop_guard_write_invalidation_pingpong_and_jitter():
    # 1. Ping-pong cycle with CHANGING error classes counts as progress (NOT blocked)
    g_prog = ToolLoopGuard(warn_limit=3, hard_limit=4)
    for i, err in enumerate(("ImportError", "NameError", "TypeError")):
        c_t = _call(f"pt{i}", "execute_console_command", {"command": "pytest"})
        assert g_prog.inspect_and_record(c_t).blocked is False
        g_prog.record_results([_exec(f"pt{i}", "execute_console_command", status="error", error=err)])
        c_e = _call(f"pe{i}", "write_file", {"file_path": "a.py", "content": f"v{i}"})
        assert g_prog.inspect_and_record(c_e).blocked is False
        g_prog.record_results([_exec(f"pe{i}", "write_file", status="success")])

    # 2. Ping-pong cycle repeating the SAME error class triggers pingpong_error_cycle
    g_pp = ToolLoopGuard(warn_limit=3, hard_limit=4)
    blocked_pp = None
    for i in range(4):
        c_t = _call(f"st{i}", "execute_console_command", {"command": "pytest"})
        dec_t = g_pp.inspect_and_record(c_t)
        if dec_t.blocked:
            blocked_pp = dec_t
            break
        g_pp.record_results([_exec(f"st{i}", "execute_console_command", status="error", error="AssertionError")])
        c_e = _call(f"se{i}", "write_file", {"file_path": "a.py", "content": f"v{i}"})
        dec_e = g_pp.inspect_and_record(c_e)
        if dec_e.blocked:
            blocked_pp = dec_e
            break
        g_pp.record_results([_exec(f"se{i}", "write_file", status="success")])
    assert blocked_pp is not None and blocked_pp.policy == "pingpong_error_cycle"

    # Verify fresh guard: exact repeat warn -> hard_stop on non-rg tools, reset after write
    g2 = ToolLoopGuard(warn_limit=3, hard_limit=4)
    assert g2.inspect_and_record(_call("a1", "read_file", {"file_path": "x.py"})).action == "allow"
    assert g2.inspect_and_record(_call("a2", "read_file", {"file_path": "x.py"})).action == "allow"
    assert g2.inspect_and_record(_call("a3", "read_file", {"file_path": "x.py"})).action == "warn"
    d4 = g2.inspect_and_record(_call("a4", "read_file", {"file_path": "x.py"}))
    assert d4.blocked is True and d4.action == "hard_stop"

    # Successful write bumps write_epoch -> reading x.py again is allowed!
    g2.inspect_and_record(_call("w1", "write_file", {"file_path": "x.py", "content": "new"}))
    g2.record_results([_exec("w1", "write_file", status="success")])
    assert g2.inspect_and_record(_call("a5", "read_file", {"file_path": "x.py"})).blocked is False

    # Argument-jitter stagnation hitting same error signature
    g3 = ToolLoopGuard(warn_limit=5, hard_limit=6)
    for i in range(3):
        c = _call(f"j{i}", "web_fetch", {"url": f"https://example.com/api/v1/items?page={i}&sort=asc"})
        assert g3.inspect_and_record(c).blocked is False
        g3.record_results([_exec(f"j{i}", "web_fetch", status="error", error="HTTP 403 Forbidden")])
    d_jit = g3.inspect_and_record(_call("j3", "web_fetch", {"url": "https://example.com/api/v1/items?page=3&sort=asc"}))
    assert d_jit.blocked is True and d_jit.policy == "argument_jitter_stagnation"


def test_deferred_mcp_tool_search_withholds_and_promotes_schemas():
    agent = SimpleNamespace(config={}, messages=[])
    agent.tools = BaseTool(agent)
    base_decl_count = len(agent.tools.tool_declarations)
    registry = DeferredToolRegistry()
    for i in range(25):
        decl = {
            "type": "function",
            "function": {
                "name": f"mcp__svc__tool_{i}",
                "description": f"Performs {'invoice billing' if i == 7 else 'generic'} operation {i}",
                "parameters": {"type": "object", "properties": {"payload": {"type": "string", "description": "x" * 200}}},
            },
        }
        applied = agent.tools.register_deferred_tool(decl, lambda payload="", _i=i: f"ok-{_i}")
        registry.add(applied)
    bind_deferred_tool_search(agent, registry)

    # Only tool_search was added to outbound tool_declarations — all 25 heavy schemas stayed off-wire!
    assert len(agent.tools.tool_declarations) == base_decl_count + 1
    assert "mcp__svc__tool_7" in agent.tools.function_map

    # ReDoS unbounded regex is rejected mechanically
    bad = json.loads(agent.tools.execute_tool("tool_search", {"query": "regex:a+b+c+"}))
    assert bad["status"] == "error"

    # Keyword search promotes matching schema into tool_declarations
    res = json.loads(agent.tools.execute_tool("tool_search", {"query": "invoice billing"}))
    assert res["status"] == "success"
    assert "mcp__svc__tool_7" in res["newly_promoted"]
    active_names = {d["function"]["name"] for d in agent.tools.tool_declarations}
    assert "mcp__svc__tool_7" in active_names


def test_workspace_read_before_write_hash_gate_and_write_payload_elision(tmp_path: Path):
    agent = SimpleNamespace(config={}, _agentpark_workspace_root=str(tmp_path))
    target = tmp_path / "demo.py"

    # 1. Brand-new file creation is allowed without prior read_file
    r_new = json.loads(write_file(str(target), "v1 = 1\n", agent=agent))
    assert r_new["status"] == "success"

    # 2. A fresh agent trying to overwrite an existing file blindly is BLOCKED
    agent2 = SimpleNamespace(config={}, _agentpark_workspace_root=str(tmp_path))
    r_blind = json.loads(write_file(str(target), "blind overwrite\n", agent=agent2))
    assert r_blind["status"] == "blocked" and r_blind["policy"] == "read_before_write_guard"
    assert target.read_text(encoding="utf-8") == "v1 = 1\n"

    # 3. After read_file, write_file succeeds; external disk modification invalidates stale hash
    r_read = json.loads(read_file(str(target), agent=agent2))
    assert r_read["status"] == "success"
    r_ok = json.loads(write_file(str(target), "v2 = 2\n", agent=agent2))
    assert r_ok["status"] == "success"

    target.write_text("external edit\n", encoding="utf-8")
    r_stale = json.loads(write_file(str(target), "v3 = 3\n", agent=agent2))
    assert r_stale["status"] == "blocked" and "stale" in r_stale["error"].lower()

    # 4. Outbound request-view elision collapses superseded/blocked write_file payloads
    big = "A" * 2000
    history = [
        {"role": "user", "content": "edit"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "w1", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"file_path": "a.py", "content": big})}}]},
        {"role": "tool", "tool_call_id": "w1", "content": '{"status":"success"}'},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "w2", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"file_path": "a.py", "content": big})}}]},
        {"role": "tool", "tool_call_id": "w2", "content": '{"status":"blocked"}'},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "w3", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"file_path": "a.py", "content": big})}}]},
        {"role": "tool", "tool_call_id": "w3", "content": '{"status":"success"}'},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "w4", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"file_path": "b.py", "content": big})}}]},
        {"role": "tool", "tool_call_id": "w4", "content": '{"status":"success"}'},
    ]
    elided = elide_superseded_write_payloads(history, keep_latest=2, min_chars=400)
    # w1 (superseded & older than keep_latest=2) and w2 (blocked) are elided; w3 & w4 preserved!
    assert "elided write_file payload" in elided[1]["tool_calls"][0]["function"]["arguments"]
    assert "write was blocked/failed" in elided[3]["tool_calls"][0]["function"]["arguments"]
    assert big in elided[5]["tool_calls"][0]["function"]["arguments"]
    assert big in elided[7]["tool_calls"][0]["function"]["arguments"]
    # Original history dict was never mutated
    assert big in history[1]["tool_calls"][0]["function"]["arguments"]
