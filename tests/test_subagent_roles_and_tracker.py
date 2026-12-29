"""Tests for named subagent roles (SubagentRoleRegistry) and dual-state SubagentTracker."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from src.runtime_context.agent_runtime_context import AgentRuntimeContext, bind_agent_runtime_context
from src.tool.base_tool import BaseTool
from src.tool.subagent_roles import SubagentRoleDefinition, SubagentRoleRegistry
from src.tool.subagent_tools import (
    build_subagent_tool_declarations,
    run_subagent,
    run_subagent_declaration,
    run_subagents,
)
from src.tool.subagent_tracker import SubagentTracker, subagent_tracker_for
from src.tool.tool_call_protocol import ToolCallEnvelope
from src.tool.tool_tasks import tool_task_scope


class _FakeSubAgent:
    def __init__(self, provider_id, system_prompt, model_id, agent_config=None):
        self.provider_name = provider_id
        self.system_prompt = system_prompt
        self.selected_model_id = model_id
        self.agent_config = agent_config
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


def _make_parent(tmp_path, *, access_role="developer", subagent_depth=0, on_event=None, registry=None, config=None):
    parent = SimpleNamespace(
        provider_name="GPT_Example",
        selected_model_id="gpt-6.2-sol",
        config=dict(config or {"model": "gpt-6.2-sol"}),
        _agent_invocation=SimpleNamespace(provider_id="GPT_Example"),
        tool_event_callback=on_event,
        cancel_event=None,
        cancel_check=None,
    )
    if registry is not None:
        parent.subagent_role_registry = registry
    bind_agent_runtime_context(
        parent,
        AgentRuntimeContext(
            task_id="task-1",
            graph_id="default",
            node_id="Agent1",
            node_type_id="agent_node",
            workspace_root=str(tmp_path),
            working_path=str(tmp_path),
            access_role=access_role,
            subagent_depth=subagent_depth,
        ),
    )
    return parent


def test_role_registry_defaults_json_loading_and_security_validation(tmp_path):
    default_reg = SubagentRoleRegistry()
    assert default_reg.get("research").mode == "research"
    assert default_reg.get("worker").mode == "worker"
    assert not default_reg.has_custom_roles()

    roles_file = tmp_path / "roles.json"
    roles_file.write_text(
        json.dumps({
            "subagent_roles": [
                {
                    "name": "security_reviewer",
                    "description": "Audits auth and permissions read-only.",
                    "mode": "research",
                    "instructions": "Focus exclusively on auth boundaries.",
                    "model_id": "gpt-6.2-audit",
                    "reasoning_effort": "high",
                    "allowed_tool_modules": ["file_read_tools", "rg_tools"],
                    "allowed_skills": ["security-audit"],
                    "timeout_sec": 90,
                }
            ]
        }),
        encoding="utf-8",
    )
    loaded = SubagentRoleRegistry.from_json_file(roles_file)
    assert loaded.has_custom_roles()
    role = loaded.require("security_reviewer")
    assert role.model_id == "gpt-6.2-audit"
    assert role.reasoning_effort == "high"
    assert role.allowed_tool_modules == ("file_read_tools", "rg_tools")
    assert role.timeout_sec == 90

    # Research role cannot grant write tools
    with pytest.raises(ValueError, match="disallows tool modules"):
        SubagentRoleDefinition(
            name="bad_researcher",
            description="Tries to escalate",
            mode="research",
            allowed_tool_modules=("console_tools",),
        )

    # No role can grant forbidden recursion/interaction modules
    with pytest.raises(ValueError, match="forbidden tool modules"):
        SubagentRoleDefinition(
            name="bad_worker",
            description="Tries to recurse",
            mode="worker",
            allowed_tool_modules=("subagent_tools",),
        )


def test_subagent_tracker_dual_state_dedup_and_thread_safety():
    tracker = SubagentTracker()
    ev1 = tracker.observe(
        "sub-1",
        role="Reviewer",
        role_name="security_reviewer",
        mode="research",
        parent_tool_call_id="call-parent-1",
        tool_status="pending",
        agent_status="queued",
    )
    assert ev1 is not None
    assert ev1.tool_status == "pending" and ev1.agent_status == "queued"
    assert ev1.started_at is None and ev1.finished_at is None

    # Exact duplicate observation is deduplicated -> returns None
    assert tracker.observe("sub-1", tool_status="pending", agent_status="queued") is None

    # Independent state axes: tool is running while agent is still queued, then agent runs
    ev2 = tracker.observe("sub-1", tool_status="running")
    assert ev2 is not None and ev2.tool_status == "running" and ev2.agent_status == "queued"
    assert ev2.started_at is not None and ev2.changed_fields == ("tool_status",)

    ev3 = tracker.observe("sub-1", agent_status="running")
    assert ev3 is not None and ev3.agent_status == "running" and ev3.changed_fields == ("agent_status",)

    ev4 = tracker.increment_tool_calls("sub-1")
    assert ev4 is not None and ev4.tool_calls_count == 1

    ev5 = tracker.observe("sub-1", tool_status="completed", agent_status="completed", summary="All clear")
    assert ev5 is not None and ev5.finished_at is not None and ev5.summary == "All clear"
    assert tracker.observe("sub-1", tool_status="completed", agent_status="completed", summary="All clear") is None

    # Invalid statuses fail explicitly
    with pytest.raises(ValueError, match="Invalid tool_status"):
        tracker.observe("sub-1", tool_status="bogus")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Invalid agent_status"):
        tracker.observe("sub-1", agent_status="bogus")  # type: ignore[arg-type]

    # Concurrent updates across distinct subagents stay isolated
    def worker(idx: int):
        sid = f"sub-conc-{idx}"
        tracker.observe(sid, role=f"R{idx}", tool_status="running", agent_status="running")
        for _ in range(5):
            tracker.increment_tool_calls(sid)
        tracker.observe(sid, tool_status="completed", agent_status="completed")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    for i in range(6):
        rec = tracker.get(f"sub-conc-{i}")
        assert rec is not None and rec.tool_calls_count == 5 and rec.agent_status == "completed"


def test_named_role_dispatch_enforces_whitelist_model_prompt_and_limits(tmp_path, monkeypatch):
    created: list[_FakeSubAgent] = []
    events: list[dict] = []

    def fake_create(provider_id, *, memory_file_path=None, system_prompt=None,
                    internal_memory_enabled=True, model_id=None, agent_config=None):
        sub = _FakeSubAgent(provider_id, system_prompt, model_id, agent_config=agent_config)
        created.append(sub)
        return sub

    def fake_send(sub, _ctx):
        sub.tool_event_callback({"type": "tool_call_end", "name": "rg_search_text", "call_id": "t1"})
        return {"response": "Audit clean"}

    monkeypatch.setattr("src.providers.create_agent", fake_create)
    monkeypatch.setattr("src.providers.send_agent", fake_send)

    registry = SubagentRoleRegistry([
        SubagentRoleDefinition(
            name="code_auditor",
            description="Minimal read-only auditor (no image tools).",
            mode="research",
            instructions="Check every permission boundary.",
            model_id="gpt-6.2-audit",
            reasoning_effort="high",
            allowed_tool_modules=("file_read_tools", "rg_tools"),
            timeout_sec=45,
        ),
        SubagentRoleDefinition(
            name="patch_specialist",
            description="Patch-only worker without console tools.",
            mode="worker",
            allowed_tool_modules=("file_read_tools", "apply_patch_tool"),
            timeout_sec=120,
        ),
    ])

    parent = _make_parent(tmp_path, on_event=events.append, registry=registry)
    res = json.loads(
        run_subagent(
            role="Auth Auditor",
            role_name="code_auditor",
            task="Audit auth module",
            agent=parent,
        )
    )
    assert res["status"] == "completed"
    assert res["role_name"] == "code_auditor"
    assert res["model"] == "gpt-6.2-audit"
    assert res["subagent_id"].startswith("subagent-")

    sub = created[0]
    assert "Check every permission boundary." in sub.system_prompt
    assert sub.agent_config.reasoning_effort == "high"
    funcs = set(sub.tools.function_map.keys())
    assert {"read_file", "rg_search_text", "rg_list_files"}.issubset(funcs)
    assert "view_image" not in funcs
    assert "apply_patch" not in funcs
    assert "workspace_exec" not in funcs

    # Verify subagent_activity events tracked the full lifecycle without duplicates
    activities = [e for e in events if e.get("type") == "subagent_activity"]
    assert [(a["tool_status"], a["agent_status"], a["tool_calls_count"]) for a in activities] == [
        ("pending", "queued", 0),
        ("running", "running", 0),
        ("running", "running", 1),
        ("completed", "completed", 1),
    ]
    assert activities[-1]["role_name"] == "code_auditor"

    # Worker specialist whitelist omits console_tools & workspace_exec
    res_worker = json.loads(
        run_subagent(role="Patcher", role_name="patch_specialist", task="Fix bug", agent=parent)
    )
    assert res_worker["status"] == "completed"
    worker_funcs = set(created[1].tools.function_map.keys())
    assert {"read_file", "apply_patch"}.issubset(worker_funcs)
    assert not (worker_funcs & {"execute_console_command", "workspace_exec", "run_subagent"})

    # Caller cannot escalate a research role to mode='worker'
    escalated = json.loads(
        run_subagent(role="Bad", role_name="code_auditor", mode="worker", task="Edit", agent=parent)
    )
    assert escalated["status"] == "error" and "conflicts" in escalated["error"]

    # Nondeveloper cannot invoke a worker named role
    nondev_parent = _make_parent(tmp_path, access_role="nondeveloper", registry=registry)
    denied = json.loads(run_subagent(role="Patcher", role_name="patch_specialist", task="Edit", agent=nondev_parent))
    assert denied["status"] == "error" and "developer access" in denied["error"]

    # Depth limit still applies to named roles
    nested_parent = _make_parent(tmp_path, subagent_depth=1, registry=registry)
    blocked = json.loads(run_subagent(role="Audit", role_name="code_auditor", task="Recurse", agent=nested_parent))
    assert blocked["status"] == "error" and "recursion depth" in blocked["error"]


def test_dynamic_tool_description_injection_and_parent_tool_call_id_propagation(tmp_path, monkeypatch):
    default_single, _ = build_subagent_tool_declarations(SubagentRoleRegistry())
    assert "Available named subagent roles" not in default_single["function"]["description"]

    registry = SubagentRoleRegistry([
        SubagentRoleDefinition(
            name="doc_scanner",
            description="Scans docs quickly.",
            mode="research",
            allowed_tool_modules=("file_read_tools",),
        )
    ])
    single, batch = build_subagent_tool_declarations(registry)
    assert "doc_scanner" in single["function"]["description"]
    assert "doc_scanner" in batch["function"]["description"]
    # Module-level declaration MUST remain clean / unmutated
    assert "doc_scanner" not in run_subagent_declaration["function"]["description"]

    monkeypatch.setattr(
        "src.providers.create_agent",
        lambda pid, **kw: _FakeSubAgent(pid, kw.get("system_prompt"), kw.get("model_id"), kw.get("agent_config")),
    )
    monkeypatch.setattr("src.providers.send_agent", lambda sub, _ctx: "batch ok")

    events: list[dict] = []
    parent = _make_parent(tmp_path, on_event=events.append, registry=registry)
    with tool_task_scope(parent):
        tools = BaseTool(parent, prompt_overrides={})
        parent.tools = tools
        tools.addTool("subagent_tools")
        prepared = tools.prepare_tool_declarations()
        sub_decl = next(d for d in prepared if d["function"]["name"] == "run_subagents")
        assert "doc_scanner" in sub_decl["function"]["description"]

        exec_res = tools.execute_tool_call(
            ToolCallEnvelope(
                name="run_subagents",
                call_id="parent-batch-42",
                arguments={
                    "tasks": [
                        {"role": "Doc A", "role_name": "doc_scanner", "task": "Read A"},
                        {"role": "Doc B", "role_name": "doc_scanner", "task": "Read B"},
                    ]
                },
                arguments_json="{}",
                provider="test",
            )
        )
    assert exec_res.status == "completed"
    snapshot = subagent_tracker_for(parent).snapshot()
    assert len(snapshot) == 2
    assert all(rec["parent_tool_call_id"] == "parent-batch-42" for rec in snapshot)
    assert all(rec["role_name"] == "doc_scanner" for rec in snapshot)
    assert all(rec["tool_status"] == "completed" and rec["agent_status"] == "completed" for rec in snapshot)
