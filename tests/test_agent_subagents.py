"""Tests for lightweight in-node subagents (isolation, safety guards, and parallel fan-out)."""
from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

from src.runtime_cancellation import CancellationRequested, raise_if_cancel_requested
from src.runtime_context.agent_runtime_context import (
    AgentRuntimeContext,
    bind_agent_runtime_context,
    get_agent_runtime_context,
)
from src.tool.base_tool import BaseTool
from src.tool.subagent_runtime import MAX_OUTPUT_CHARS
from src.tool.subagent_tools import run_subagent, run_subagents
from src.tool.toolset_registry import resolve_toolset


def test_subagent_tools_is_independent_opt_in_toolset():
    from functions import system_tools

    assert "run_subagent" not in system_tools.__all__
    assert "run_subagents" not in system_tools.__all__
    entries = resolve_toolset("subagent_tools")
    names = {decl["function"]["name"] for decl, _ in entries}
    assert names == {"run_subagent", "run_subagents"}


class _FakeSubAgent:
    def __init__(self, provider_id, system_prompt, model_id):
        self.provider_name = provider_id
        self.system_prompt = system_prompt
        self.selected_model_id = model_id
        self.config = {"model": model_id}
        self.tools = BaseTool(self, prompt_overrides={})
        self.messages: list[tuple[str, object]] = []
        self.cancel_event = None
        self.cancel_check = None
        self.tool_event_callback = None

    def addTool(self, name):
        self.tools.addTool(name)

    def Message(self, role, content, persist=True):
        self.messages.append((role, content))


def _make_parent_agent(tmp_path, *, access_role="developer", subagent_depth=0, on_event=None):
    parent = SimpleNamespace(
        provider_name="GPT_Example",
        selected_model_id="gpt-6.2-sol",
        config={"model": "gpt-6.2-sol"},
        _agent_invocation=SimpleNamespace(provider_id="GPT_Example"),
        tool_event_callback=on_event,
        cancel_event=None,
        cancel_check=None,
    )
    bind_agent_runtime_context(
        parent,
        AgentRuntimeContext(
            task_id="task-1",
            graph_id="default",
            node_id="Agent1",
            node_type_id="agent_node",
            workspace_root=str(tmp_path),
            working_path=str(tmp_path),
            knowledge_ids=("kb-1",),
            access_role=access_role,
            subagent_depth=subagent_depth,
        ),
    )
    return parent


def test_run_subagent_research_mode_is_read_only_and_isolated(tmp_path, monkeypatch):
    created: list[_FakeSubAgent] = []
    notices: list[dict] = []

    def fake_create_agent(provider_id, *, memory_file_path=None, system_prompt=None,
                          internal_memory_enabled=True, model_id=None, agent_config=None):
        assert memory_file_path is None
        assert internal_memory_enabled is False
        assert agent_config.stream is False
        sub = _FakeSubAgent(provider_id, system_prompt, model_id)
        created.append(sub)
        return sub

    def fake_send_agent(sub, send_ctx):
        sub_ctx = get_agent_runtime_context(sub)
        assert sub_ctx.subagent_depth == 1
        assert sub_ctx.working_path == str(tmp_path)
        assert sub_ctx.knowledge_ids == ("kb-1",)
        assert sub_ctx.consume_mid_turn_user_inputs is None
        # Simulate one tool call completed inside the subagent
        sub.tool_event_callback({"type": "tool_call_end", "name": "rg_search_text", "call_id": "c1"})
        return {"response": "Found definition in foo.py:12"}

    monkeypatch.setattr("src.providers.create_agent", fake_create_agent)
    monkeypatch.setattr("src.providers.send_agent", fake_send_agent)

    parent = _make_parent_agent(tmp_path, on_event=notices.append)
    raw = run_subagent(
        role="Codebase Researcher",
        task="Find where foo is defined",
        mode="research",
        context="Focus on src/",
        agent=parent,
    )
    payload = json.loads(raw)
    assert payload["status"] == "completed"
    assert payload["mode"] == "research"
    assert payload["output"] == "Found definition in foo.py:12"
    assert payload["tool_calls"] == 1
    assert payload["truncated"] is False

    sub = created[0]
    funcs = set(sub.tools.function_map.keys())
    assert {"read_file", "rg_search_text", "rg_list_files", "view_image"}.issubset(funcs)
    assert not (funcs & {"apply_patch", "execute_console_command", "workspace_exec", "ask_user", "run_subagent", "run_subagents"})
    stages = [n.get("stage") for n in notices if n.get("type") == "runtime_notice"]
    assert stages == ["subagent_started", "subagent_completed"]
    activity_events = [n for n in notices if n.get("type") == "subagent_activity"]
    assert activity_events
    assert activity_events[-1]["tool_status"] == "completed"
    assert activity_events[-1]["agent_status"] == "completed"
    assert activity_events[-1]["tool_calls_count"] == 1


def test_run_subagent_worker_mode_permissions_and_depth_guard(tmp_path, monkeypatch):
    created: list[_FakeSubAgent] = []

    def fake_create_agent(provider_id, **kwargs):
        sub = _FakeSubAgent(provider_id, kwargs.get("system_prompt"), kwargs.get("model_id"))
        created.append(sub)
        return sub

    monkeypatch.setattr("src.providers.create_agent", fake_create_agent)
    monkeypatch.setattr("src.providers.send_agent", lambda sub, ctx: "Patched and verified")

    # Developer worker mode gets patch + shell + workspace_exec, but NO ask_user/update_plan/subagent
    dev_parent = _make_parent_agent(tmp_path, access_role="developer")
    worker_res = json.loads(run_subagent(role="Patch Worker", task="Apply fix", mode="worker", agent=dev_parent))
    assert worker_res["status"] == "completed"
    funcs = set(created[0].tools.function_map.keys())
    assert {"apply_patch", "execute_console_command", "workspace_exec"}.issubset(funcs)
    assert not (funcs & {"ask_user", "tips", "update_plan", "run_subagent", "run_subagents"})

    # Non-developer cannot launch worker subagents
    nondev_parent = _make_parent_agent(tmp_path, access_role="nondeveloper")
    denied = json.loads(run_subagent(role="Worker", task="Edit file", mode="worker", agent=nondev_parent))
    assert denied["status"] == "error"
    assert "developer access" in denied["error"]

    # Depth guard prevents recursive subagent spawning
    nested_parent = _make_parent_agent(tmp_path, subagent_depth=1)
    blocked = json.loads(run_subagent(role="Nested", task="Recurse", mode="research", agent=nested_parent))
    assert blocked["status"] == "error"
    assert "recursion depth" in blocked["error"]


def test_run_subagents_executes_in_parallel_and_preserves_order(tmp_path, monkeypatch):
    barrier = threading.Barrier(3, timeout=5)

    def fake_create_agent(provider_id, **kwargs):
        return _FakeSubAgent(provider_id, kwargs.get("system_prompt"), kwargs.get("model_id"))

    def fake_send_agent(sub, ctx):
        # All 3 subagents must reach the barrier concurrently; sequential execution would deadlock/timeout
        barrier.wait()
        prompt = str(sub.messages[-1][1])
        return f"result for {prompt}"

    monkeypatch.setattr("src.providers.create_agent", fake_create_agent)
    monkeypatch.setattr("src.providers.send_agent", fake_send_agent)

    parent = _make_parent_agent(tmp_path)
    raw = run_subagents(
        tasks=[
            {"role": "Researcher A", "task": "module-A"},
            {"role": "Researcher B", "task": "module-B"},
            {"role": "Researcher C", "task": "module-C"},
        ],
        max_concurrency=3,
        agent=parent,
    )
    payload = json.loads(raw)
    assert payload["status"] == "completed"
    assert payload["total"] == 3
    assert payload["succeeded"] == 3
    assert payload["failed"] == 0
    assert [r["role"] for r in payload["results"]] == ["Researcher A", "Researcher B", "Researcher C"]
    assert [r["output"] for r in payload["results"]] == [
        "result for module-A",
        "result for module-B",
        "result for module-C",
    ]


def test_run_subagent_bounds_output_and_enforces_timeout(tmp_path, monkeypatch):
    def fake_create_agent(provider_id, **kwargs):
        return _FakeSubAgent(provider_id, kwargs.get("system_prompt"), kwargs.get("model_id"))

    monkeypatch.setattr("src.providers.create_agent", fake_create_agent)
    monkeypatch.setattr("src.providers.send_agent", lambda sub, ctx: "x" * (MAX_OUTPUT_CHARS + 500))

    parent = _make_parent_agent(tmp_path)
    bounded = json.loads(run_subagent(role="Verbose Researcher", task="Dump info", agent=parent))
    assert bounded["status"] == "completed"
    assert bounded["truncated"] is True
    assert bounded["output_chars"] == MAX_OUTPUT_CHARS + 500
    assert len(bounded["output"]) == MAX_OUTPUT_CHARS

    # Timeout test (use fast patched timer interval)
    def slow_send(sub, ctx):
        for _ in range(50):
            raise_if_cancel_requested(sub.cancel_event)
            time.sleep(0.05)
        return "never"

    monkeypatch.setattr("src.providers.send_agent", slow_send)
    import src.tool.subagent_runtime as sub_rt
    orig_timer = sub_rt.threading.Timer
    monkeypatch.setattr(sub_rt.threading, "Timer", lambda _sec, fn: orig_timer(0.1, fn))

    timed = json.loads(run_subagent(role="Slow Researcher", task="Hang", timeout_sec=5, agent=parent))
    assert timed["status"] == "timeout"
    assert "timed out" in timed["error"]
