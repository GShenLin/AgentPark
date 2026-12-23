"""End-to-end tests for sidebar drag grouping, listGroup inspection, leader dispatch, and session feedback."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.agent_groups.contracts import GroupConflict, GroupPermissionError
from src.agent_groups.delegation import DispatchGroupTask, ListGroupTasks, ReportGroupTaskResult
from src.agent_groups.membership import GroupMembership
from src.agent_groups.repository import GroupRepository
from src.node_storage.node_session_store import create_session, write_session
from src.web_backend.companion_mcp_groups import CompanionMcpGroupTools
from src.web_backend.group_api import register_group_routes
from src.web_backend.group_task_runtime import GroupTaskRuntime, extract_group_task_meta
from src.web_backend.request_access import has_owner_access


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _build_env(tmp_path: Path):
    graph_dir = tmp_path / "proj"
    graph_dir.mkdir()
    _write_json(graph_dir / "graph.json", {
        "id": "proj",
        "name": "Project",
        "node_notes": {
            "leader": "总控与任务编排",
            "coder": "擅长修改编程工具与 Python 后端",
            "reviewer": "擅长代码审查与测试验证",
        },
    })
    _write_json(graph_dir / "leader" / "config.json", {
        "node_id": "leader",
        "DisplayName": "MF_Antigravity",
        "type_id": "acp_agent_node",
        "working_path": "E:/Project/Demo",
        "auth_mode": "native",
        "state": "idle",
        "tools": ["filesystem"],
        "skills": ["archify"],
        "api_key": "must-never-leak",
    })
    _write_json(graph_dir / "coder" / "config.json", {
        "node_id": "coder",
        "DisplayName": "改进编程工具",
        "type_id": "agent_node",
        "provider_id": "openai",
        "model": "gpt-5",
        "working_path": "E:/Project/Demo",
        "state": "idle",
        "tools": ["console_tools", "file_write_tools"],
        "skills": ["node-memory", "knowledge"],
        "mcp_servers": ["agentpark"],
        "plugins": ["git-helper"],
        "secret_token": "hidden-secret",
        "_internal": True,
    })
    _write_json(graph_dir / "reviewer" / "config.json", {
        "node_id": "reviewer",
        "DisplayName": "代码审查",
        "type_id": "codex_node",
        "provider_id": "openai",
        "model": "gpt-5-codex",
        "state": "idle",
        "tools": [],
        "skills": ["code-review"],
    })

    enqueued_tasks: list[dict] = []
    enqueued_feedback: list[dict] = []
    live_outputs: dict[tuple[str, str], dict] = {}
    published_events: list[tuple[str, dict]] = []

    def enqueue_session_task(node_id: str, payload: dict, *, graph_id: str, title: str):
        session_id = f"member-sess-{len(enqueued_tasks) + 1}"
        enqueued_tasks.append({"graph_id": graph_id, "node_id": node_id, "title": title, "payload": payload, "session_id": session_id})
        return {"ok": True, "duplicate": False, "session_id": session_id}

    def enqueue_node_instance_pending(node_id: str, payload: dict, *, graph_id: str = ""):
        enqueued_feedback.append({"graph_id": graph_id, "node_id": node_id, "payload": payload})
        return {"ok": True, "duplicate": False}

    def require_node(node, graph, request):
        if node not in {"leader", "coder", "reviewer"}:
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
    return graph_dir, core, enqueued_tasks, enqueued_feedback, live_outputs, published_events


def test_sidebar_assign_creates_boundsless_group_and_auto_dissolves_when_ungrouped(tmp_path):
    graph_dir, core, *_ = _build_env(tmp_path)
    app = FastAPI()
    register_group_routes(app, core)
    client = TestClient(app, client=("127.0.0.1", 50001))

    created = client.post("/api/graphs/proj/groups/assign", json={"member_id": "coder", "target_id": "leader"})
    assert created.status_code == 200, created.text
    group = created.json()
    assert group["bounds"] is None
    assert group["leader_id"] == "leader"
    assert group["name"] == "MF_Antigravity"
    assert [m["node_id"] for m in group["members"]] == ["leader", "coder"]

    joined = client.post("/api/graphs/proj/groups/assign", json={"member_id": "reviewer", "target_id": "leader"})
    assert joined.status_code == 200, joined.text
    assert [m["node_id"] for m in joined.json()["members"]] == ["leader", "coder", "reviewer"]

    # Removing one member keeps the 2-member group intact.
    removed_one = client.put("/api/graphs/proj/group-members/reviewer", json={
        "target_group_id": None, "expected_source": group["id"],
    })
    assert removed_one.status_code == 200
    assert len(client.get("/api/graphs/proj/groups").json()["groups"]) == 1

    # Removing the last member of a sidebar (bounds=None) group auto-dissolves it cleanly.
    removed_last = client.put("/api/graphs/proj/group-members/coder", json={
        "target_group_id": None, "expected_source": group["id"],
    })
    assert removed_last.status_code == 200
    assert client.get("/api/graphs/proj/groups").json()["groups"] == []

    # Removing the last member of a canvas-created (bounds!=None) group from sidebar also dissolves it.
    bounded = client.post("/api/graphs/proj/groups", json={
        "name": "Canvas Team",
        "bounds": {"x": 0, "y": 0, "width": 600, "height": 320},
        "members": [{"node_id": "leader"}, {"node_id": "coder"}],
    })
    assert bounded.status_code == 200
    removed_from_sidebar = client.put("/api/graphs/proj/group-members/coder", json={
        "target_group_id": None,
        "expected_source": bounded.json()["id"],
        "dissolve_if_singleton": True,
    })
    assert removed_from_sidebar.status_code == 200
    assert client.get("/api/graphs/proj/groups").json()["groups"] == []


def test_list_group_exposes_note_tools_skills_and_sanitized_config(tmp_path):
    graph_dir, core, *_ = _build_env(tmp_path)
    repo = GroupRepository(graph_dir)
    GroupMembership(repo).assign_under("coder", "leader", group_name="MF_Antigravity")

    listing = core.group_tasks.list_group("proj", "leader", session_id="leader-sess-99")
    assert listing["is_leader"] is True
    assert listing["leader_id"] == "leader"
    assert listing["your_session_id"] == "leader-sess-99"
    by_id = {m["node_id"]: m for m in listing["members"]}

    coder = by_id["coder"]
    assert coder["name"] == "改进编程工具"
    assert coder["note"] == "擅长修改编程工具与 Python 后端"
    assert coder["tools"] == ["console_tools", "file_write_tools"]
    assert coder["skills"] == ["node-memory", "knowledge"]
    assert coder["mcp_servers"] == ["agentpark"]
    assert coder["plugins"] == ["git-helper"]
    assert coder["config"]["provider_id"] == "openai"
    assert coder["config"]["model"] == "gpt-5"
    assert coder["config"]["working_path"] == "E:/Project/Demo"
    assert "secret_token" not in coder["config"]
    assert "_internal" not in coder["config"]
    assert "api_key" not in by_id["leader"]["config"]


def test_leader_dispatch_progress_and_member_feedback_to_originating_session(tmp_path):
    graph_dir, core, enqueued_tasks, enqueued_feedback, live_outputs, _ = _build_env(tmp_path)
    repo = GroupRepository(graph_dir)
    GroupMembership(repo).assign_under("coder", "leader", group_name="MF_Antigravity")

    # Non-leader cannot dispatch tasks.
    with pytest.raises(GroupPermissionError):
        core.group_tasks.dispatch_task(
            "proj", "coder", "default",
            DispatchGroupTask(member_id="leader", title="Unauthorized", prompt="Nope"),
        )

    # Leader dispatches task from a specific session_id.
    res = core.group_tasks.dispatch_task(
        "proj", "leader", "leader-sess-abc",
        DispatchGroupTask(member_id="coder", title="优化工具参数校验", prompt="请补充参数边界检查并跑单测"),
    )
    assert res["ok"] is True
    task_id = res["task"]["id"]
    assert res["task"]["leader_session_id"] == "leader-sess-abc"
    assert res["task"]["member_session_id"] == "member-sess-1"
    assert len(enqueued_tasks) == 1
    assert enqueued_tasks[0]["payload"]["source"] == "group_task"
    assert extract_group_task_meta(enqueued_tasks[0]["payload"]["payload"])["dispatch_id"] == task_id

    # Mark running and verify live progress is visible via listGroupTasks.
    core.group_tasks.mark_turn_started("proj", "coder", task_id, member_session_id="member-sess-1")
    live_outputs[("proj", "member-sess-1")] = {"text": "Running pytest on tool_validator..."}
    listed = core.group_tasks.list_tasks("proj", "leader", ListGroupTasks(member_id="coder"))
    assert listed["count"] == 1
    assert listed["tasks"][0]["status"] == "running"
    assert "Running pytest" in listed["tasks"][0]["live"]["live_output_preview"]

    # Member calls reportGroupTaskResult -> routes feedback into a brand-new leader session with full task context.
    reported = core.group_tasks.report_result(
        "proj", "coder",
        ReportGroupTaskResult(
            task_id=task_id,
            status="completed",
            summary="已完成参数校验并全部通过单测",
            artifacts=["src/tool/validator.py"],
        ),
        member_session_id="member-sess-1",
    )
    assert reported["ok"] is True
    assert reported["feedback_delivered"] is True
    assert reported["origin_leader_session_id"] == "leader-sess-abc"
    assert reported["leader_session_id"] != "leader-sess-abc"
    assert enqueued_feedback == []
    feedback_tasks = [item for item in enqueued_tasks if item["payload"]["source"] == "group_task_feedback"]
    assert len(feedback_tasks) == 1
    feedback = feedback_tasks[0]
    assert feedback["node_id"] == "leader"
    assert feedback["session_id"] == reported["leader_session_id"]
    assert feedback["title"] == "组汇报：优化工具参数校验"
    text_part = feedback["payload"]["payload"]["parts"][0]["text"]
    assert "原派发任务要求:\n请补充参数边界检查并跑单测" in text_part
    assert "派发源会话: leader-sess-abc" in text_part
    assert "已完成参数校验并全部通过单测" in text_part
    assert "src/tool/validator.py" in text_part

    # Follow-up explicit report in the same session spawns another brand-new leader session
    # and carries the prior report in `此前汇报记录`.
    followup = core.group_tasks.report_result(
        "proj", "coder",
        ReportGroupTaskResult(
            status="failed",
            summary="补充复测发现翻滚按键无响应、防御计数未累加。",
        ),
        member_session_id="member-sess-1",
    )
    assert followup["ok"] is True
    assert followup["feedback_delivered"] is True
    assert followup["leader_session_id"] != reported["leader_session_id"]
    feedback_tasks = [item for item in enqueued_tasks if item["payload"]["source"] == "group_task_feedback"]
    assert len(feedback_tasks) == 2
    assert feedback_tasks[1]["session_id"] == followup["leader_session_id"]
    assert feedback_tasks[1]["title"] == "组异常：优化工具参数校验"
    assert feedback_tasks[1]["payload"]["idempotency_key"] != feedback_tasks[0]["payload"]["idempotency_key"]
    followup_text = feedback_tasks[1]["payload"]["payload"]["parts"][0]["text"]
    assert "翻滚按键无响应" in followup_text
    assert "此前汇报记录:" in followup_text
    assert "已完成参数校验并全部通过单测" in followup_text


def test_cancellation_stays_quiet_and_only_runtime_crash_auto_reports_to_leader(tmp_path):
    graph_dir, core, enqueued_tasks, enqueued_feedback, _, _ = _build_env(tmp_path)
    repo = GroupRepository(graph_dir)
    GroupMembership(repo).assign_under("coder", "leader", group_name="MF_Antigravity")

    # 1. User cancellation marks task cancelled WITHOUT spamming leader with generic cancel text.
    cancelled_res = core.group_tasks.dispatch_task(
        "proj", "leader", "leader-sess-cancel",
        DispatchGroupTask(member_id="coder", title="会被中止的任务", prompt="执行测试"),
    )
    t1 = cancelled_res["task"]
    core.group_tasks.mark_turn_started("proj", "coder", t1["id"], member_session_id=t1["member_session_id"])
    core.group_tasks.handle_turn_cancelled("proj", "coder", t1["group_id"], t1["id"], reason="Node run cancelled.")
    listed1 = core.group_tasks.list_tasks("proj", "leader", ListGroupTasks(task_id=t1["id"]))
    assert listed1["tasks"][0]["status"] == "cancelled"
    assert [item for item in enqueued_tasks if item["payload"]["source"] == "group_task_feedback"] == []
    assert enqueued_feedback == []

    # 2. Genuine unhandled runtime exception marks task failed and reports the crash to a fresh leader session.
    crash_res = core.group_tasks.dispatch_task(
        "proj", "leader", "leader-sess-crash",
        DispatchGroupTask(member_id="coder", title="检查日志", prompt="帮我看下最新报错"),
    )
    t2 = crash_res["task"]
    core.group_tasks.mark_turn_started("proj", "coder", t2["id"], member_session_id=t2["member_session_id"])
    core.group_tasks.handle_turn_runtime_error(
        "proj", "coder", t2["group_id"], t2["id"],
        error="RuntimeError: upstream provider 502", member_session_id=t2["member_session_id"],
    )
    crash_reports = [item for item in enqueued_tasks if item["payload"]["source"] == "group_task_feedback"]
    assert len(crash_reports) == 1
    assert crash_reports[0]["node_id"] == "leader"
    assert crash_reports[0]["session_id"] != "leader-sess-crash"
    assert "upstream provider 502" in crash_reports[0]["payload"]["payload"]["parts"][0]["text"]
    assert "原派发任务要求:\n帮我看下最新报错" in crash_reports[0]["payload"]["payload"]["parts"][0]["text"]


def test_companion_mcp_group_tools_bind_caller_session(tmp_path):
    graph_dir, core, enqueued_tasks, enqueued_feedback, _, _ = _build_env(tmp_path)
    repo = GroupRepository(graph_dir)
    GroupMembership(repo).assign_under("coder", "leader", group_name="MF_Antigravity")
    mcp_tools = CompanionMcpGroupTools(core)

    leader_caller = {"graph_id": "proj", "node_id": "leader", "session_id": "mcp-sess-7"}
    info = mcp_tools.list_group(caller=leader_caller)
    assert info["is_leader"] is True
    assert info["your_session_id"] == "mcp-sess-7"

    sent = mcp_tools.dispatch_group_task(
        member_id="coder", title="MCP 派发测试", prompt="执行测试", caller=leader_caller,
    )
    assert sent["ok"] is True
    assert sent["task"]["leader_session_id"] == "mcp-sess-7"

    member_caller = {"graph_id": "proj", "node_id": "coder", "session_id": sent["task"]["member_session_id"]}
    done = mcp_tools.report_group_task_result(summary="MCP 汇报成功", caller=member_caller)
    assert done["ok"] is True
    assert done["origin_leader_session_id"] == "mcp-sess-7"
    assert done["leader_session_id"] != "mcp-sess-7"
    assert enqueued_feedback == []
    feedback_tasks = [item for item in enqueued_tasks if item["payload"]["source"] == "group_task_feedback"]
    assert len(feedback_tasks) == 1
    assert feedback_tasks[0]["node_id"] == "leader"
    assert feedback_tasks[0]["session_id"] == done["leader_session_id"]


def test_list_group_exposes_recent_sessions_and_dispatch_can_reuse_existing_session(tmp_path):
    graph_dir, core, enqueued_tasks, enqueued_pending, _, _ = _build_env(tmp_path)
    repo = GroupRepository(graph_dir)
    GroupMembership(repo).assign_under("coder", "leader", group_name="MF_Antigravity")

    coder_cfg = str(graph_dir / "coder" / "config.json")
    active_session = create_session(coder_cfg, "工具边界排查")
    archived_session = create_session(coder_cfg, "旧归档会话")
    archived_session["archived"] = True
    write_session(coder_cfg, archived_session)
    chat_session = create_session(coder_cfg, "项目群聊", group_chat_id="chat-1")

    listing = core.group_tasks.list_group("proj", "leader")
    coder = next(m for m in listing["members"] if m["node_id"] == "coder")
    assert coder["supports_sessions"] is True
    session_ids = [item["session_id"] for item in coder["recent_sessions"]]
    assert active_session["id"] in session_ids
    assert archived_session["id"] not in session_ids
    assert chat_session["id"] not in session_ids

    # Reusing an active session routes via enqueue_node_instance_pending with explicit session_id.
    res = core.group_tasks.dispatch_task(
        "proj", "leader", "leader-sess-1",
        DispatchGroupTask(
            member_id="coder",
            title="补齐空字符串校验",
            prompt="请在刚才那次修改的基础上补上空字符串校验",
            member_session_id=active_session["id"],
        ),
    )
    assert res["ok"] is True
    assert res["reused_session"] is True
    assert res["task"]["member_session_id"] == active_session["id"]
    assert enqueued_tasks == []
    assert len(enqueued_pending) == 1
    assert enqueued_pending[0]["node_id"] == "coder"
    assert enqueued_pending[0]["payload"]["session_id"] == active_session["id"]
    assert enqueued_pending[0]["payload"]["source"] == "group_task"

    # Archived, missing, or group-chat sessions are rejected cleanly.
    for bad_id in (archived_session["id"], "0" * 32, chat_session["id"]):
        with pytest.raises(GroupConflict):
            core.group_tasks.dispatch_task(
                "proj", "leader", "leader-sess-1",
                DispatchGroupTask(
                    member_id="coder",
                    title="Invalid reuse",
                    prompt="Should fail",
                    member_session_id=bad_id,
                ),
            )

    # Companion MCP also forwards member_session_id cleanly.
    mcp_tools = CompanionMcpGroupTools(core)
    mcp_res = mcp_tools.dispatch_group_task(
        member_id="coder",
        title="MCP 续接会话",
        prompt="继续测试",
        member_session_id=active_session["id"],
        caller={"graph_id": "proj", "node_id": "leader", "session_id": "mcp-sess-9"},
    )
    assert mcp_res["ok"] is True
    assert mcp_res["reused_session"] is True
    assert mcp_res["task"]["member_session_id"] == active_session["id"]
