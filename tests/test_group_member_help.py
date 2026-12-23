"""Tests for mid-task member-to-leader help requests (askGroupLeader)."""
from __future__ import annotations

import pytest

from src.agent_groups.contracts import GroupConflict, GroupPermissionError
from src.agent_groups.delegation import AskGroupLeader, DispatchGroupTask, ListGroupTasks, ReportGroupTaskResult
from src.agent_groups.membership import GroupMembership
from src.agent_groups.repository import GroupRepository
from src.node_storage.node_session_store import create_session
from src.web_backend.companion_mcp_groups import CompanionMcpGroupTools
from src.web_backend.group_task_runtime import extract_group_task_meta
from tests.test_group_delegation_workflow import _build_env


def test_member_mid_task_help_pauses_fallback_and_leader_reply_resumes_same_task(tmp_path):
    graph_dir, core, enqueued_tasks, enqueued_pending, _, _ = _build_env(tmp_path)
    repo = GroupRepository(graph_dir)
    GroupMembership(repo).assign_under("coder", "leader", group_name="MF_Antigravity")

    # Create a real session on member so dispatchGroupTask(member_session_id=...) validates cleanly.
    coder_cfg = str(graph_dir / "coder" / "config.json")
    member_session = create_session(coder_cfg, "序章实机测试")
    member_sid = member_session["id"]

    dispatched = core.group_tasks.dispatch_task(
        "proj",
        "leader",
        "leader-sess-main",
        DispatchGroupTask(
            member_id="coder",
            title="序章实机测试",
            prompt="跑通 L_Opening_Prologue 序章",
            member_session_id=member_sid,
        ),
    )
    task_id = dispatched["task"]["id"]
    assert dispatched["resumed_task"] is False
    core.group_tasks.mark_turn_started("proj", "coder", task_id, member_session_id=member_sid)

    # Member hits a blocker mid-task and asks leader for help (pause_for_reply=True).
    asked = core.group_tasks.ask_leader(
        "proj",
        "coder",
        AskGroupLeader(
            task_id=task_id,
            message="火龙在 Zone A 出生点不断秒杀测试角色，请先修复刷新配置。",
            artifacts=["E:/Project/MF_5.6/Saved/Logs/MF.log"],
            pause_for_reply=True,
        ),
        member_session_id=member_sid,
        active_dispatch_id=task_id,
    )
    assert asked["ok"] is True
    assert asked["delivered"] is True
    assert asked["leader_id"] == "leader"
    assert asked["origin_leader_session_id"] == "leader-sess-main"
    assert asked["leader_session_id"] != "leader-sess-main"
    assert asked["task"]["status"] == "running"
    assert asked["task"]["waiting_for_leader"] is True
    assert len(asked["task"]["help_requests"]) == 1
    assert asked["task"]["help_requests"][0]["callback_session_id"] == asked["leader_session_id"]

    # Leader received the mid-task help message in a brand-new session with full original prompt context.
    help_deliveries = [item for item in enqueued_tasks if item["payload"]["source"] == "group_task_help"]
    assert len(help_deliveries) == 1
    assert help_deliveries[0]["node_id"] == "leader"
    assert help_deliveries[0]["session_id"] == asked["leader_session_id"]
    assert help_deliveries[0]["title"].startswith("组求助：序章实机测试")
    help_text = help_deliveries[0]["payload"]["payload"]["parts"][0]["text"]
    assert "[组员中途求助]" in help_text
    assert "原派发任务要求:\n跑通 L_Opening_Prologue 序章" in help_text
    assert "派发源会话: leader-sess-main" in help_text
    assert "火龙在 Zone A 出生点不断秒杀测试角色" in help_text
    assert member_sid in help_text

    # While waiting for leader help (without calling reportGroupTaskResult), task stays running with no feedback sent.
    feedback_deliveries = [item for item in enqueued_tasks if item["payload"]["source"] == "group_task_feedback"]
    assert feedback_deliveries == []
    listed = core.group_tasks.list_tasks("proj", "leader", ListGroupTasks(task_id=task_id))
    assert listed["tasks"][0]["status"] == "running"
    assert listed["tasks"][0]["waiting_for_leader"] is True

    # Leader fixes the bug inside the fresh help session and replies via dispatchGroupTask -> resumes SAME task
    # without overwriting the immutable originating leader_session_id!
    resumed = core.group_tasks.dispatch_task(
        "proj",
        "leader",
        asked["leader_session_id"],
        DispatchGroupTask(
            member_id="coder",
            title="火龙已修复",
            prompt="已移除出生点旁火龙并重启关卡，请继续从 Zone A 测下去。",
            member_session_id=member_sid,
        ),
    )
    assert resumed["ok"] is True
    assert resumed["resumed_task"] is True
    assert resumed["task"]["id"] == task_id
    assert resumed["task"]["leader_session_id"] == "leader-sess-main"
    assert resumed["task"]["waiting_for_leader"] is False
    assert resumed["task"]["help_requests"][0]["leader_reply"].startswith("已移除出生点旁火龙")
    assert resumed["task"]["help_requests"][0]["reply_session_id"] == asked["leader_session_id"]
    assert resumed["task"]["help_requests"][0]["replied_at"] is not None

    resume_items = [
        item for item in enqueued_pending
        if item["node_id"] == "coder" and item["payload"]["source"] == "group_task"
    ]
    assert len(resume_items) == 2
    assert "[组长协助回复]" in resume_items[-1]["payload"]["payload"]["parts"][0]["text"]
    assert extract_group_task_meta(resume_items[-1]["payload"]["payload"])["dispatch_id"] == task_id

    # Member finishes the resumed task and calls reportGroupTaskResult -> delivers final feedback into ANOTHER fresh session.
    done = core.group_tasks.report_result(
        "proj",
        "coder",
        ReportGroupTaskResult(task_id=task_id, status="completed", summary="序章 0-1~0-4 已全部跑通。"),
        member_session_id=member_sid,
        active_dispatch_id=task_id,
    )
    assert done["ok"] is True
    assert done["task"]["status"] == "completed"
    assert done["feedback_delivered"] is True
    assert done["origin_leader_session_id"] == "leader-sess-main"
    assert done["leader_session_id"] != asked["leader_session_id"]
    feedback_deliveries = [item for item in enqueued_tasks if item["payload"]["source"] == "group_task_feedback"]
    assert len(feedback_deliveries) == 1
    feedback_text = feedback_deliveries[0]["payload"]["payload"]["parts"][0]["text"]
    assert "序章 0-1~0-4 已全部跑通" in feedback_text
    assert "原派发任务要求:\n跑通 L_Opening_Prologue 序章" in feedback_text
    assert "历史求助与协助记录:" in feedback_text
    assert "已移除出生点旁火龙并重启关卡" in feedback_text
    assert [item for item in enqueued_pending if item["node_id"] == "leader"] == []


def test_member_non_blocking_help_and_permissions_and_mcp(tmp_path):
    graph_dir, core, enqueued_tasks, _, _, _ = _build_env(tmp_path)
    repo = GroupRepository(graph_dir)
    GroupMembership(repo).assign_under("coder", "leader", group_name="MF_Antigravity")
    mcp_tools = CompanionMcpGroupTools(core)

    # Leader cannot ask themselves for help.
    leader_caller = {"graph_id": "proj", "node_id": "leader", "session_id": "leader-sess-1"}
    denied = mcp_tools.ask_group_leader(message="self help", caller=leader_caller)
    assert denied["ok"] is False
    assert "leader" in denied["error"]["message"].lower()

    # Dispatch task via MCP.
    sent = mcp_tools.dispatch_group_task(
        member_id="coder", title="并行协助测试", prompt="先检查 UI 字体", caller=leader_caller,
    )
    task_id = sent["task"]["id"]
    member_sid = sent["task"]["member_session_id"]
    member_caller = {"graph_id": "proj", "node_id": "coder", "session_id": member_sid, "dispatch_id": task_id}

    # Member calls askGroupLeader with pause_for_reply=False via MCP -> notifies leader while keeping waiting_for_leader=False.
    asked = mcp_tools.ask_group_leader(
        message="发现光柱文字缺字，你顺便看下，我先继续跑完流程。",
        pause_for_reply=False,
        caller=member_caller,
    )
    assert asked["ok"] is True
    assert asked["delivered"] is True
    assert asked["task"]["status"] == "running"
    assert asked["task"]["waiting_for_leader"] is False

    # Member explicitly completes the task via reportGroupTaskResult.
    done = mcp_tools.report_group_task_result(
        summary="主流程已跑完。",
        caller=member_caller,
    )
    assert done["ok"] is True
    listed = core.group_tasks.list_tasks("proj", "leader", ListGroupTasks(task_id=task_id))
    assert listed["tasks"][0]["status"] == "completed"

    # Asking mid-task help on an already completed task fails cleanly.
    with pytest.raises(GroupConflict, match="completed"):
        core.group_tasks.ask_leader(
            "proj", "coder", AskGroupLeader(task_id=task_id, message="太晚了"),
            member_session_id=member_sid,
        )

    # Ad-hoc help (without active task) also creates a fresh leader session.
    adhoc = core.group_tasks.ask_leader(
        "proj", "coder", AskGroupLeader(message="有一个临时问题想先确认"),
        member_session_id="default",
    )
    assert adhoc["ok"] is True
    assert adhoc["task"] is None
    assert adhoc["origin_leader_session_id"] == "default"
    assert adhoc["leader_session_id"] != "default"
    assert any(
        item["node_id"] == "leader"
        and item["session_id"] == adhoc["leader_session_id"]
        and item["payload"]["source"] == "group_task_help"
        and "临时问题" in item["payload"]["payload"]["parts"][0]["text"]
        for item in enqueued_tasks
    )
