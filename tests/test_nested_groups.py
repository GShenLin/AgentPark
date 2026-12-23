"""Comprehensive tests for multi-level nested collaboration groups (simultaneous leader + member)."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.agent_groups.agent_tools import bind_group_tools, build_group_context_message
from src.agent_groups.contracts import (
    CreateGroup,
    GroupConflict,
    GroupMember,
    GroupPermissionError,
)
from src.agent_groups.delegation import (
    AskGroupLeader,
    DispatchGroupTask,
    ListGroupTasks,
    ReportGroupTaskResult,
)
from src.agent_groups.deletion_restore import restore_deleted_member
from src.agent_groups.membership import GroupMembership
from src.agent_groups.node_lifecycle import node_departure, node_rename
from src.agent_groups.repository import GroupRepository
from src.knowledge.node_access import knowledge_scopes
from src.node_storage.node_session_store import create_session
from src.sqlite_runtime import connect_sqlite
from src.tool.base_tool import BaseTool
from src.web_backend.companion_mcp_groups import CompanionMcpGroupTools
from src.web_backend.group_task_runtime import GroupTaskRuntime
from src.web_backend.request_access import has_owner_access


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _build_nested_env(tmp_path: Path):
    graph_dir = tmp_path / "org"
    graph_dir.mkdir()
    _write_json(graph_dir / "graph.json", {
        "id": "org",
        "name": "Org",
        "node_notes": {
            "director": "项目总监",
            "lead": "研发组长",
            "coder": "后端工程师",
            "qa": "测试工程师",
            "solo": "独立顾问",
        },
    })
    nodes = {
        "director": ("项目总监", "acp_agent_node"),
        "lead": ("研发组长", "agent_node"),
        "coder": ("后端工程师", "agent_node"),
        "qa": ("测试工程师", "agent_node"),
        "solo": ("独立顾问", "agent_node"),
    }
    for node_id, (display_name, type_id) in nodes.items():
        _write_json(graph_dir / node_id / "config.json", {
            "node_id": node_id,
            "DisplayName": display_name,
            "type_id": type_id,
            "state": "idle",
            "tools": [],
            "skills": [],
        })

    enqueued_tasks: list[dict] = []
    enqueued_pending: list[dict] = []
    live_outputs: dict[tuple[str, str], dict] = {}
    published_events: list[tuple[str, dict]] = []

    def enqueue_session_task(node_id: str, payload: dict, *, graph_id: str, title: str):
        cfg_path = str(graph_dir / node_id / "config.json")
        created = create_session(cfg_path, title)
        session_id = created["id"]
        enqueued_tasks.append({
            "graph_id": graph_id,
            "node_id": node_id,
            "title": title,
            "payload": payload,
            "session_id": session_id,
        })
        return {"ok": True, "duplicate": False, "session_id": session_id}

    def enqueue_node_instance_pending(node_id: str, payload: dict, *, graph_id: str = ""):
        enqueued_pending.append({"graph_id": graph_id, "node_id": node_id, "payload": payload})
        return {"ok": True, "duplicate": False}

    def require_node(node, graph, request):
        if node not in nodes:
            raise HTTPException(404, "node not found")

    live_store = SimpleNamespace(get=lambda graph_id, key: live_outputs.get((graph_id, key), {}))
    core = SimpleNamespace(
        access_api=SimpleNamespace(message_access_metadata=lambda request: {
            "_access_role": "developer" if has_owner_access(request) else "nondeveloper",
        }),
        graph_runtime=SimpleNamespace(
            _sanitize_graph_id=lambda value: value,
            _graph_dir=lambda value: str(tmp_path / value),
        ),
        graph_api=SimpleNamespace(require_graph_visible=lambda *args: None),
        graph_events=SimpleNamespace(publish=lambda graph_id, event: published_events.append((graph_id, event))),
        node_live_outputs=live_store,
        session_live_outputs=live_store,
        node_ops=SimpleNamespace(
            require_node_visible=require_node,
            _node_is_private=lambda graph, node: False,
            enqueue_session_task=enqueue_session_task,
            enqueue_node_instance_pending=enqueue_node_instance_pending,
        ),
    )
    core.group_tasks = GroupTaskRuntime(core)
    return graph_dir, core, enqueued_tasks, enqueued_pending, live_outputs, published_events


def test_multilevel_nesting_shared_members_cycles_and_leader_guards(tmp_path):
    graph_dir, *_ = _build_nested_env(tmp_path)
    repo = GroupRepository(graph_dir)
    membership = GroupMembership(repo)

    # Level 1: director -> lead
    g_dir = membership.assign_under("lead", "director", group_name="项目总监")
    assert g_dir.leader_id == "director"
    assert [m.node_id for m in g_dir.members] == ["director", "lead"]

    # Level 2: lead -> coder (lead is now BOTH member of g_dir and leader of g_lead)
    g_lead = membership.assign_under("coder", "lead", group_name="研发组长")
    assert g_lead.id != g_dir.id
    assert g_lead.leader_id == "lead"
    assert [m.node_id for m in g_lead.members] == ["lead", "coder"]

    # Level 3: coder -> qa
    g_coder = membership.assign_under("qa", "coder", group_name="后端工程师")
    assert g_coder.leader_id == "coder"
    assert [m.node_id for m in g_coder.members] == ["coder", "qa"]

    # Verify dual-role lookups at every level.
    assert repo.node_group_roles("director")[0].id == g_dir.id
    assert repo.node_group_roles("director")[1] == []
    assert repo.node_group_roles("lead")[0].id == g_lead.id
    assert [g.id for g in repo.node_group_roles("lead")[1]] == [g_dir.id]
    assert repo.node_group_roles("coder")[0].id == g_coder.id
    assert [g.id for g in repo.node_group_roles("coder")[1]] == [g_lead.id]
    assert repo.node_group_roles("qa")[0] is None
    assert [g.id for g in repo.node_group_roles("qa")[1]] == [g_coder.id]

    # Shared member: assign coder under director as well -> coder belongs to BOTH g_lead AND g_dir!
    shared_dir = membership.assign_under("coder", "director", group_name="项目总监")
    assert shared_dir.id == g_dir.id
    assert {m.node_id for m in repo.get(g_dir.id).members} == {"director", "lead", "coder"}
    assert {m.node_id for m in repo.get(g_lead.id).members} == {"lead", "coder"}
    assert {g.id for g in repo.parent_groups("coder")} == {g_lead.id, g_dir.id}
    assert repo.led_group("coder").id == g_coder.id

    # Idempotent re-assign to same target does not duplicate member.
    again = membership.assign_under("coder", "director", group_name="项目总监")
    assert again.id == g_dir.id
    assert len([m for m in repo.get(g_dir.id).members if m.node_id == "coder"]) == 1

    # Mutual / cyclic membership is allowed: director can become a member of lead's group!
    g_lead_with_dir = membership.assign_under("director", "lead", group_name="研发组长")
    assert g_lead_with_dir.id == g_lead.id
    assert {m.node_id for m in repo.get(g_lead.id).members} == {"lead", "coder", "director"}
    assert [g.id for g in repo.parent_groups("director")] == [g_lead.id]
    assert repo.led_group("director").id == g_dir.id

    # Self-assignment is still rejected.
    with pytest.raises(GroupConflict, match="under itself"):
        membership.assign_under("director", "director", group_name="self")

    # Leader promotion guards: still cannot promote a member who already leads another group,
    # BUT CAN demote a leader who is also a member of another group (multi-member is allowed!).
    with pytest.raises(GroupConflict, match="组长"):
        membership.set_leader(g_dir.id, expected_leader_id="director", leader_id="lead")
    promoted = membership.set_leader(g_coder.id, expected_leader_id="coder", leader_id="qa")
    assert promoted.leader_id == "qa"
    assert repo.led_group("qa").id == g_coder.id
    assert repo.led_group("coder") is None
    assert {g.id for g in repo.parent_groups("coder")} == {g_lead.id, g_dir.id, g_coder.id}

    # Removing coder from g_dir detaches ONLY from g_dir, preserving g_lead and g_coder!
    membership.move("coder", None, expected_source=g_dir.id, dissolve_if_singleton=True)
    assert {g.id for g in repo.parent_groups("coder")} == {g_lead.id, g_coder.id}
    assert "coder" not in {m.node_id for m in repo.get(g_dir.id).members}


def test_three_level_delegation_help_escalation_and_tool_binding(tmp_path):
    graph_dir, core, enqueued_tasks, enqueued_pending, _, _ = _build_nested_env(tmp_path)
    repo = GroupRepository(graph_dir)
    membership = GroupMembership(repo)

    g_dir = membership.assign_under("lead", "director", group_name="项目总监")
    g_lead = membership.assign_under("coder", "lead", group_name="研发组长")

    # Verify tool registration for top-level leader, dual-role sub-leader, and leaf member.
    def bound_tool_names(node_id: str) -> set[str]:
        agent = SimpleNamespace(Message=lambda *args, **kwargs: None)
        agent.tools = BaseTool(agent)
        builtin = set(agent.tools.function_map)
        assert bind_group_tools(agent, node_directory=str(graph_dir / node_id), node_id=node_id, role="system")
        return set(agent.tools.function_map) - builtin

    assert bound_tool_names("director") == {"listGroup", "dispatchGroupTask", "listGroupTasks"}
    assert bound_tool_names("lead") == {
        "listGroup", "dispatchGroupTask", "listGroupTasks", "askGroupLeader", "reportGroupTaskResult",
    }
    assert bound_tool_names("coder") == {"listGroup", "askGroupLeader", "reportGroupTaskResult"}

    # Verify listGroup inspection at each level.
    dir_view = core.group_tasks.list_group("org", "director", session_id="dir-sess-1")
    assert dir_view["is_leader"] is True
    assert dir_view["is_member"] is False
    assert "parent_group" not in dir_view
    lead_entry_in_dir = next(m for m in dir_view["members"] if m["node_id"] == "lead")
    assert lead_entry_in_dir["sub_group"]["group_id"] == g_lead.id
    assert lead_entry_in_dir["sub_group"]["member_count"] == 1
    assert lead_entry_in_dir["sub_group"]["members"][0]["node_id"] == "coder"

    lead_view = core.group_tasks.list_group("org", "lead", session_id="lead-sess-0")
    assert lead_view["is_leader"] is True
    assert lead_view["is_member"] is True
    assert lead_view["group_id"] == g_lead.id
    assert {m["node_id"] for m in lead_view["members"]} == {"lead", "coder"}
    assert lead_view["parent_group"]["group_id"] == g_dir.id
    assert lead_view["parent_group"]["leader_id"] == "director"

    coder_view = core.group_tasks.list_group("org", "coder", session_id="coder-sess-0")
    assert coder_view["is_leader"] is False
    assert coder_view["is_member"] is True
    assert coder_view["group_id"] == g_lead.id
    assert coder_view["leader_id"] == "lead"

    # Cross-level dispatch restrictions: director cannot bypass lead to dispatch directly to coder;
    # lead cannot dispatch upward to director.
    with pytest.raises(GroupPermissionError):
        core.group_tasks.dispatch_task(
            "org", "director", "dir-sess-1",
            DispatchGroupTask(member_id="coder", title="Skip level", prompt="Direct"),
        )
    with pytest.raises(GroupPermissionError):
        core.group_tasks.dispatch_task(
            "org", "lead", "lead-sess-0",
            DispatchGroupTask(member_id="director", title="Upward", prompt="Reverse"),
        )

    # 1) Director dispatches top-level task to Lead.
    d1 = core.group_tasks.dispatch_task(
        "org", "director", "dir-sess-1",
        DispatchGroupTask(member_id="lead", title="完成登录模块", prompt="协调后端完成登录接口"),
    )
    task_dir_to_lead = d1["task"]["id"]
    lead_sess = d1["task"]["member_session_id"]
    core.group_tasks.mark_turn_started("org", "lead", task_dir_to_lead, member_session_id=lead_sess)

    # Even when active_dispatch_id is empty (e.g. subsequent turn after child feedback),
    # dual-role context prompt still includes session_task for parent group!
    ctx_text, _ = build_group_context_message(str(graph_dir / "lead"), "lead", session_id=lead_sess)
    ctx_payload = json.loads(ctx_text.split("\n")[-1])
    assert ctx_payload["is_leader"] is True
    assert ctx_payload["is_member"] is True
    assert ctx_payload["parent_group"]["leader_id"] == "director"
    assert ctx_payload["session_task"]["task_id"] == task_dir_to_lead

    # 2) Lead dispatches subtask downward to Coder from lead_sess.
    d2 = core.group_tasks.dispatch_task(
        "org", "lead", lead_sess,
        DispatchGroupTask(member_id="coder", title="实现 OAuth 回调", prompt="编写 OAuth 回调与单测"),
    )
    task_lead_to_coder = d2["task"]["id"]
    coder_sess = d2["task"]["member_session_id"]
    core.group_tasks.mark_turn_started("org", "coder", task_lead_to_coder, member_session_id=coder_sess)

    # 3) Coder asks Lead for mid-task help -> routes to a fresh session on lead (NOT director!)
    # and carries parent_dispatch_id so lead's fresh session knows about director's parent task.
    help_c = core.group_tasks.ask_leader(
        "org", "coder",
        AskGroupLeader(task_id=task_lead_to_coder, message="回调地址用哪个域名？", pause_for_reply=True),
        member_session_id=coder_sess,
        active_dispatch_id=task_lead_to_coder,
    )
    assert help_c["leader_id"] == "lead"
    assert help_c["origin_leader_session_id"] == lead_sess
    assert help_c["leader_session_id"] != lead_sess
    assert enqueued_tasks[-1]["node_id"] == "lead"
    assert enqueued_tasks[-1]["session_id"] == help_c["leader_session_id"]
    lead_help_text = enqueued_tasks[-1]["payload"]["payload"]["parts"][0]["text"]
    assert "关联上级任务:" in lead_help_text
    assert task_dir_to_lead in lead_help_text
    assert "完成登录模块" in lead_help_text

    # 4) Lead escalates help upward to Director from the fresh help session -> routes to a fresh session on director!
    help_l = core.group_tasks.ask_leader(
        "org", "lead",
        AskGroupLeader(task_id=task_dir_to_lead, message="客户 OAuth 回调域名未确认，请指示", pause_for_reply=True),
        member_session_id=help_c["leader_session_id"],
    )
    assert help_l["leader_id"] == "director"
    assert help_l["origin_leader_session_id"] == "dir-sess-1"
    assert help_l["leader_session_id"] != "dir-sess-1"
    assert help_l["task"]["id"] == task_dir_to_lead
    assert enqueued_tasks[-1]["node_id"] == "director"
    assert enqueued_tasks[-1]["session_id"] == help_l["leader_session_id"]

    # 5) Director replies to Lead -> resumes task_dir_to_lead; Lead replies to Coder -> resumes task_lead_to_coder.
    resumed_lead = core.group_tasks.dispatch_task(
        "org", "director", help_l["leader_session_id"],
        DispatchGroupTask(member_id="lead", member_session_id=lead_sess, title="域名确认", prompt="使用 auth.example.com"),
    )
    assert resumed_lead["resumed_task"] is True
    assert resumed_lead["task"]["id"] == task_dir_to_lead
    assert resumed_lead["task"]["leader_session_id"] == "dir-sess-1"

    resumed_coder = core.group_tasks.dispatch_task(
        "org", "lead", help_c["leader_session_id"],
        DispatchGroupTask(member_id="coder", member_session_id=coder_sess, title="域名确认", prompt="使用 auth.example.com"),
    )
    assert resumed_coder["resumed_task"] is True
    assert resumed_coder["task"]["id"] == task_lead_to_coder
    assert resumed_coder["task"]["leader_session_id"] == lead_sess

    # 6) Coder reports completion -> delivered into a fresh session on lead carrying parent task info.
    mcp_tools = CompanionMcpGroupTools(core)
    coder_done = mcp_tools.report_group_task_result(
        summary="OAuth 回调已完成并测试通过",
        caller={"graph_id": "org", "node_id": "coder", "session_id": coder_sess},
    )
    assert coder_done["ok"] is True
    assert coder_done["origin_leader_session_id"] == lead_sess
    assert coder_done["leader_session_id"] != lead_sess
    assert coder_done["leader_session_id"] != help_c["leader_session_id"]
    assert enqueued_tasks[-1]["node_id"] == "lead"
    assert enqueued_tasks[-1]["session_id"] == coder_done["leader_session_id"]
    assert task_dir_to_lead in enqueued_tasks[-1]["payload"]["payload"]["parts"][0]["text"]

    # 7) Lead inspects tasks: sees subordinate task in `tasks` and own assigned task in `assigned_tasks`.
    lead_tasks = mcp_tools.list_group_tasks(caller={"graph_id": "org", "node_id": "lead", "session_id": lead_sess})
    assert lead_tasks["tasks"][0]["id"] == task_lead_to_coder
    assert lead_tasks["tasks"][0]["status"] == "completed"
    assert lead_tasks["assigned_tasks"][0]["id"] == task_dir_to_lead
    assert lead_tasks["parent_leader_id"] == "director"
    by_parent_id = core.group_tasks.list_tasks("org", "lead", ListGroupTasks(task_id=task_dir_to_lead))
    assert by_parent_id["tasks"][0]["id"] == task_dir_to_lead

    # 8) Lead wakes up in lead_sess (without active_dispatch_id) and reports final result UP to Director!
    lead_done = mcp_tools.report_group_task_result(
        summary="登录模块已由研发小组完成并验收通过",
        artifacts=["src/auth/oauth.py"],
        caller={"graph_id": "org", "node_id": "lead", "session_id": lead_sess},
    )
    assert lead_done["ok"] is True
    assert lead_done["task"]["id"] == task_dir_to_lead
    assert lead_done["origin_leader_session_id"] == "dir-sess-1"
    assert lead_done["leader_session_id"] != "dir-sess-1"
    assert lead_done["leader_session_id"] != help_l["leader_session_id"]
    assert enqueued_tasks[-1]["node_id"] == "director"
    assert enqueued_tasks[-1]["session_id"] == lead_done["leader_session_id"]
    assert "登录模块已由研发小组完成" in enqueued_tasks[-1]["payload"]["payload"]["parts"][0]["text"]

    # Top-level leader has no superior group to report to or ask for help.
    denied_report = mcp_tools.report_group_task_result(
        summary="nowhere",
        caller={"graph_id": "org", "node_id": "director", "session_id": "dir-sess-1"},
    )
    assert denied_report["ok"] is False
    denied_help = mcp_tools.ask_group_leader(
        message="nowhere",
        caller={"graph_id": "org", "node_id": "director", "session_id": "dir-sess-1"},
    )
    assert denied_help["ok"] is False


def test_dual_role_lifecycle_rename_privacy_knowledge_and_departure_restore(tmp_path):
    graph_dir, *_ = _build_nested_env(tmp_path)
    repo = GroupRepository(graph_dir)
    membership = GroupMembership(repo)

    g_dir = membership.assign_under("lead", "director", group_name="项目总监")
    g_dir = membership.assign_under("solo", "director", group_name="项目总监")
    g_lead = membership.assign_under("coder", "lead", group_name="研发组长")

    # Configure distinct knowledge libraries on parent and child groups -> dual-role node inherits both.
    membership.configure(g_dir.id, repo.get(g_dir.id).revision, knowledge_ids=["lib-org", "lib-shared"])
    membership.configure(g_lead.id, repo.get(g_lead.id).revision, knowledge_ids=["lib-shared", "lib-dev"])
    lead_scopes = knowledge_scopes([], node_id="lead", node_directory=graph_dir / "lead")
    assert set(lead_scopes["group"]) == {"lib-org", "lib-shared", "lib-dev"}
    assert len(lead_scopes["group"]) == 3

    # Privacy protection propagates to BOTH groups.
    membership.protect_member_history("lead")
    assert repo.get(g_dir.id).private is True
    assert repo.get(g_lead.id).private is True

    # Renaming dual-role node updates BOTH groups and role rows cleanly.
    with node_rename(str(graph_dir), "lead", "tech_lead"):
        pass
    assert repo.led_group("tech_lead").id == g_lead.id
    assert [g.id for g in repo.parent_groups("tech_lead")] == [g_dir.id]
    assert repo.get(g_lead.id).leader_id == "tech_lead"
    assert "tech_lead" in {m.node_id for m in repo.get(g_dir.id).members}

    # When top-level leader departs g_dir (members: [director, tech_lead, solo]),
    # detach skips tech_lead (already leads g_lead!) and promotes solo cleanly!
    membership.move("director", None, expected_source=g_dir.id)
    assert repo.get(g_dir.id).leader_id == "solo"
    assert repo.led_group("solo").id == g_dir.id
    assert repo.led_group("tech_lead").id == g_lead.id

    # Departure and undo restore for a dual-role node handles BOTH board groups.
    with node_departure(str(graph_dir), "tech_lead", reason="deleted") as snapshot:
        pass
    assert repo.member_groups("tech_lead") == []
    assert repo.get(g_lead.id).leader_id == "coder"
    with restore_deleted_member(str(graph_dir), snapshot):
        pass
    assert {g.id for g in repo.member_groups("tech_lead")} == {g_dir.id, g_lead.id}


def test_schema_v7_migrates_cleanly_to_v8_for_nested_groups(tmp_path):
    graph_dir = tmp_path / "legacy"
    graph_dir.mkdir()
    db_path = graph_dir / "groups.sqlite3"
    group_doc = {
        "id": "g1",
        "name": "Alpha",
        "kind": "board",
        "objective": "",
        "knowledge_ids": [],
        "bounds": None,
        "members": [{"node_id": "a", "role": ""}, {"node_id": "b", "role": ""}],
        "leader_id": "a",
        "tasks": [],
        "revision": 1,
        "dissolved": False,
        "private": False,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    db = connect_sqlite(db_path, isolation_level=None, foreign_keys=True)
    try:
        db.executescript("""
            CREATE TABLE groups (id TEXT PRIMARY KEY, document TEXT NOT NULL);
            CREATE TABLE members (node_id TEXT PRIMARY KEY, group_id TEXT NOT NULL REFERENCES groups(id));
            CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, group_id TEXT NOT NULL, kind TEXT NOT NULL, actor_id TEXT, payload TEXT NOT NULL, created_at TEXT NOT NULL);
            CREATE TABLE deliveries (event_seq INTEGER NOT NULL, node_id TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, PRIMARY KEY(event_seq, node_id));
            CREATE TABLE delivery_progress (event_seq INTEGER NOT NULL, node_id TEXT NOT NULL, started_at TEXT NOT NULL, PRIMARY KEY(event_seq, node_id));
            CREATE TABLE message_requests (group_id TEXT NOT NULL, actor_key TEXT NOT NULL, request_id TEXT NOT NULL, command TEXT NOT NULL, event_seq INTEGER NOT NULL, PRIMARY KEY(group_id, actor_key, request_id));
            CREATE TABLE group_dispatches (id TEXT PRIMARY KEY, group_id TEXT NOT NULL, leader_node_id TEXT NOT NULL, leader_session_id TEXT NOT NULL, member_node_id TEXT NOT NULL, member_session_id TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, document TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
            PRAGMA user_version=7;
        """)
        db.execute("INSERT INTO groups VALUES(?, ?)", ("g1", json.dumps(group_doc)))
        db.executemany("INSERT INTO members VALUES(?, ?)", [("a", "g1"), ("b", "g1")])
    finally:
        db.close()

    repo = GroupRepository(graph_dir)
    with repo.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 9
    assert repo.led_group("a").id == "g1"
    assert [g.id for g in repo.parent_groups("b")] == ["g1"]

    # Immediately supports nesting c under b, sharing b under c (cycle), and sharing c under a!
    g2 = GroupMembership(repo).assign_under("c", "b", group_name="Sub")
    assert repo.led_group("b").id == g2.id
    assert [g.id for g in repo.parent_groups("b")] == ["g1"]
    assert [g.id for g in repo.parent_groups("c")] == [g2.id]
    g1_updated = GroupMembership(repo).assign_under("c", "a", group_name="Alpha")
    assert g1_updated.id == "g1"
    assert {g.id for g in repo.parent_groups("c")} == {"g1", g2.id}
    g3 = GroupMembership(repo).assign_under("a", "b", group_name="Sub")
    assert g3.id == g2.id
    assert [g.id for g in repo.parent_groups("a")] == [g2.id]


def test_shared_member_across_multiple_leaders_and_mutual_delegation(tmp_path):
    """One shared node (coder) belongs to two leaders (director & lead), plus mutual leader-member."""
    graph_dir, core, enqueued_tasks, enqueued_pending, _, _ = _build_nested_env(tmp_path)
    repo = GroupRepository(graph_dir)
    membership = GroupMembership(repo)
    mcp_tools = CompanionMcpGroupTools(core)

    # Both director and lead share the same coder node without duplicating it!
    g_dir = membership.assign_under("coder", "director", group_name="MF_Antigravity")
    g_lead = membership.assign_under("coder", "lead", group_name="AP_Antigravity")
    assert g_dir.id != g_lead.id
    assert {g.id for g in repo.parent_groups("coder")} == {g_dir.id, g_lead.id}

    # listGroup for shared member lists BOTH parent_groups.
    coder_view = core.group_tasks.list_group("org", "coder", session_id="coder-idle")
    assert coder_view["is_leader"] is False
    assert coder_view["is_member"] is True
    assert {pg["leader_id"] for pg in coder_view["parent_groups"]} == {"director", "lead"}

    # Both leaders dispatch independent tasks to the same coder node concurrently.
    d_dir = core.group_tasks.dispatch_task(
        "org", "director", "dir-sess-A",
        DispatchGroupTask(member_id="coder", title="Director任务", prompt="来自Director"),
    )
    d_lead = core.group_tasks.dispatch_task(
        "org", "lead", "lead-sess-B",
        DispatchGroupTask(member_id="coder", title="Lead任务", prompt="来自Lead"),
    )
    task_dir = d_dir["task"]["id"]
    sess_dir = d_dir["task"]["member_session_id"]
    task_lead = d_lead["task"]["id"]
    sess_lead = d_lead["task"]["member_session_id"]
    assert sess_dir != sess_lead
    core.group_tasks.mark_turn_started("org", "coder", task_dir, member_session_id=sess_dir)
    core.group_tasks.mark_turn_started("org", "coder", task_lead, member_session_id=sess_lead)

    # Context message inside sess_lead identifies lead's group & session_task accurately.
    ctx_text, _ = build_group_context_message(str(graph_dir / "coder"), "coder", session_id=sess_lead)
    ctx_payload = json.loads(ctx_text.split("\n")[-1])
    assert ctx_payload["leader_id"] == "lead"
    assert ctx_payload["session_task"]["task_id"] == task_lead
    assert ctx_payload["session_task"]["leader_node_id"] == "lead"
    assert len(ctx_payload["parent_groups"]) == 2

    # Coder asks for help from sess_lead -> automatically routes to a fresh session on lead (NOT director)!
    help_res = mcp_tools.ask_group_leader(
        message="需要确认Lead任务细节",
        caller={"graph_id": "org", "node_id": "coder", "session_id": sess_lead},
    )
    assert help_res["ok"] is True
    assert help_res["leader_id"] == "lead"
    assert help_res["origin_leader_session_id"] == "lead-sess-B"
    assert help_res["leader_session_id"] != "lead-sess-B"
    assert enqueued_tasks[-1]["node_id"] == "lead"
    assert enqueued_tasks[-1]["session_id"] == help_res["leader_session_id"]

    # Coder reports result from sess_dir (without passing task_id) -> routes to a fresh session on director!
    rep_dir = mcp_tools.report_group_task_result(
        summary="Director任务完成",
        caller={"graph_id": "org", "node_id": "coder", "session_id": sess_dir},
    )
    assert rep_dir["ok"] is True
    assert rep_dir["task"]["id"] == task_dir
    assert rep_dir["origin_leader_session_id"] == "dir-sess-A"
    assert rep_dir["leader_session_id"] != "dir-sess-A"
    assert enqueued_tasks[-1]["node_id"] == "director"
    assert enqueued_tasks[-1]["session_id"] == rep_dir["leader_session_id"]

    # Coder reports result from sess_lead -> routes to a fresh session on lead!
    rep_lead = mcp_tools.report_group_task_result(
        summary="Lead任务完成",
        caller={"graph_id": "org", "node_id": "coder", "session_id": sess_lead},
    )
    assert rep_lead["ok"] is True
    assert rep_lead["task"]["id"] == task_lead
    assert rep_lead["origin_leader_session_id"] == "lead-sess-B"
    assert rep_lead["leader_session_id"] != "lead-sess-B"
    assert rep_lead["leader_session_id"] != help_res["leader_session_id"]
    assert enqueued_tasks[-1]["node_id"] == "lead"
    assert enqueued_tasks[-1]["session_id"] == rep_lead["leader_session_id"]

    # Proactive askGroupLeader from an unrelated session with multiple leaders requires task_id or leader_id.
    ambiguous = mcp_tools.ask_group_leader(
        message="请教一个问题",
        caller={"graph_id": "org", "node_id": "coder", "session_id": "brand-new-sess"},
    )
    assert ambiguous["ok"] is False
    explicit = mcp_tools.ask_group_leader(
        message="请教Director",
        leader_id="director",
        caller={"graph_id": "org", "node_id": "coder", "session_id": "brand-new-sess"},
    )
    assert explicit["ok"] is True
    assert explicit["leader_id"] == "director"

    # Mutual leader-member: director becomes a member of coder's own group!
    g_coder = membership.assign_under("director", "coder", group_name="后端工程师")
    assert g_coder.leader_id == "coder"
    d_mutual = core.group_tasks.dispatch_task(
        "org", "coder", "coder-lead-sess",
        DispatchGroupTask(member_id="director", title="反向协作", prompt="请协助评审"),
    )
    dir_sess_as_member = d_mutual["task"]["member_session_id"]
    dir_rep = mcp_tools.report_group_task_result(
        summary="评审意见已就绪",
        caller={"graph_id": "org", "node_id": "director", "session_id": dir_sess_as_member},
    )
    assert dir_rep["ok"] is True
    assert dir_rep["origin_leader_session_id"] == "coder-lead-sess"
    assert dir_rep["leader_session_id"] != "coder-lead-sess"
    assert enqueued_tasks[-1]["node_id"] == "coder"
    assert enqueued_tasks[-1]["session_id"] == dir_rep["leader_session_id"]

    # listGroup for both sides of the mutual cycle terminates cleanly and shows both roles.
    dir_cycle_view = core.group_tasks.list_group("org", "director", session_id="dir-sess-A")
    assert dir_cycle_view["is_leader"] is True
    assert dir_cycle_view["is_member"] is True
    assert dir_cycle_view["parent_groups"][0]["leader_id"] == "coder"
