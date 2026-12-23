"""Tests verifying fresh-session leader callbacks preserve full task & origin context chains."""
from __future__ import annotations

from pathlib import Path

from src.agent_groups.delegation import AskGroupLeader, DispatchGroupTask, ReportGroupTaskResult
from src.agent_groups.membership import GroupMembership
from src.agent_groups.repository import GroupRepository
from src.message_protocol import build_text_envelope
from src.node_storage.node_execution_context import resolve_node_storage_paths
from src.node_storage.node_memory_store import append_node_memory_entry
from src.node_storage.node_session_store import create_session, list_sessions
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from src.web_backend.group_task_runtime import GroupTaskRuntime
from tests.test_group_delegation_workflow import _build_env
from tests.test_node_message_queue import queue_app  # noqa: F401


def _append_turn(config_path: str, session_id: str, role: str, text: str, msg_id: str) -> None:
    paths = resolve_node_storage_paths(config_path, session_id)
    env = build_text_envelope(text, role=role)
    env["id"] = msg_id
    append_node_memory_entry(paths["memory_path"], paths["messages_path"], role, env)


def test_fresh_callback_sessions_preserve_origin_excerpt_siblings_and_multi_round_history(tmp_path):
    graph_dir, core, enqueued_tasks, enqueued_pending, _, _ = _build_env(tmp_path)
    repo = GroupRepository(graph_dir)
    GroupMembership(repo).assign_under("coder", "leader", group_name="MF_Antigravity")
    GroupMembership(repo).assign_under("reviewer", "leader", group_name="MF_Antigravity")

    leader_cfg = str(graph_dir / "leader" / "config.json")
    coder_cfg = str(graph_dir / "coder" / "config.json")
    origin_sess = create_session(leader_cfg, "登录模块重构主线")["id"]
    coder_sess = create_session(coder_cfg, "OAuth2 回调实现")["id"]
    _append_turn(leader_cfg, origin_sess, "user", "把登录模块改成 OAuth2，注意必须兼容旧版 mobile token。", "msg-pre-1")
    _append_turn(leader_cfg, origin_sess, "assistant", "明白，我会把回调实现派给 coder，测试审查派给 reviewer。", "msg-pre-2")

    # Leader dispatches TWO sibling tasks from origin_sess.
    d_coder = core.group_tasks.dispatch_task(
        "proj",
        "leader",
        origin_sess,
        DispatchGroupTask(
            member_id="coder",
            title="实现 OAuth2 回调",
            prompt="实现 /oauth/callback 并保留旧 mobile token 验证路径。",
            member_session_id=coder_sess,
        ),
    )
    d_reviewer = core.group_tasks.dispatch_task(
        "proj",
        "leader",
        origin_sess,
        DispatchGroupTask(
            member_id="reviewer",
            title="编写兼容回归测试",
            prompt="覆盖新旧 token 登录路径的集成测试。",
        ),
    )
    task_id = d_coder["task"]["id"]
    assert d_coder["task"]["origin_leader_message_id"] == "msg-pre-2"
    assert "必须兼容旧版 mobile token" in d_coder["task"]["origin_context_excerpt"]

    # Meanwhile, the leader moves on to totally unrelated work in origin_sess AFTER dispatch!
    _append_turn(leader_cfg, origin_sess, "user", "顺便帮我写一首关于春天的俳句，不要管登录模块了。", "msg-post-1")
    _append_turn(leader_cfg, origin_sess, "assistant", "好的，这是一首无关的俳句。", "msg-post-2")

    # Event 1: Coder asks for help #1 -> brand-new leader session #1.
    h1 = core.group_tasks.ask_leader(
        "proj",
        "coder",
        AskGroupLeader(task_id=task_id, message="旧版 mobile token 的签名密钥从哪个配置项读？"),
        member_session_id=coder_sess,
        active_dispatch_id=task_id,
    )
    h1_sess = h1["leader_session_id"]
    assert h1_sess != origin_sess
    h1_text = enqueued_tasks[-1]["payload"]["payload"]["parts"][0]["text"]
    assert "原派发任务要求:\n实现 /oauth/callback 并保留旧 mobile token 验证路径。" in h1_text
    assert "派发前源会话上下文摘录:" in h1_text
    assert "必须兼容旧版 mobile token" in h1_text
    assert "春天的俳句" not in h1_text
    assert "同源会话其他关联任务:" in h1_text
    assert d_reviewer["task"]["id"] in h1_text
    assert "编写兼容回归测试" in h1_text

    # Leader replies from fresh help session h1_sess -> resumes task, origin leader_session_id stays intact.
    resumed = core.group_tasks.dispatch_task(
        "proj",
        "leader",
        h1_sess,
        DispatchGroupTask(
            member_id="coder",
            member_session_id=coder_sess,
            title="密钥配置说明",
            prompt="从 auth.legacy_mobile_secret 读取。",
        ),
    )
    assert resumed["resumed_task"] is True
    assert resumed["task"]["leader_session_id"] == origin_sess
    assert resumed["task"]["help_requests"][0]["reply_session_id"] == h1_sess

    # Event 2: Coder asks for help #2 -> brand-new leader session #2 (distinct from h1_sess and origin_sess!).
    h2 = core.group_tasks.ask_leader(
        "proj",
        "coder",
        AskGroupLeader(task_id=task_id, message="过期时间默认按 7 天还是 30 天？"),
        member_session_id=coder_sess,
        active_dispatch_id=task_id,
    )
    h2_sess = h2["leader_session_id"]
    assert len({origin_sess, h1_sess, h2_sess}) == 3
    h2_text = enqueued_tasks[-1]["payload"]["payload"]["parts"][0]["text"]
    assert "历史求助与协助记录:" in h2_text
    assert "旧版 mobile token 的签名密钥从哪个配置项读？" in h2_text
    assert "从 auth.legacy_mobile_secret 读取。" in h2_text
    assert "过期时间默认按 7 天还是 30 天？" in h2_text

    # Leader replies from h2_sess.
    core.group_tasks.dispatch_task(
        "proj",
        "leader",
        h2_sess,
        DispatchGroupTask(
            member_id="coder",
            member_session_id=coder_sess,
            title="过期时间确认",
            prompt="统一 30 天。",
        ),
    )

    # Event 3: Coder reports completion -> brand-new leader session #3.
    r1 = core.group_tasks.report_result(
        "proj",
        "coder",
        ReportGroupTaskResult(
            task_id=task_id,
            status="completed",
            summary="已完成 OAuth2 回调和旧 token 兼容。",
            artifacts=["src/auth/oauth.py"],
        ),
        member_session_id=coder_sess,
        active_dispatch_id=task_id,
    )
    r1_sess = r1["leader_session_id"]
    assert len({origin_sess, h1_sess, h2_sess, r1_sess}) == 4
    r1_text = enqueued_tasks[-1]["payload"]["payload"]["parts"][0]["text"]
    assert "必须兼容旧版 mobile token" in r1_text
    assert "春天的俳句" not in r1_text
    assert "统一 30 天。" in r1_text
    assert "已完成 OAuth2 回调和旧 token 兼容。" in r1_text

    # Event 4: Follow-up anomaly report -> brand-new leader session #4 with prior report history.
    r2 = core.group_tasks.report_result(
        "proj",
        "coder",
        ReportGroupTaskResult(
            task_id=task_id,
            status="failed",
            summary="压测发现 refresh token 并发刷新偶发竞态。",
        ),
        member_session_id=coder_sess,
        active_dispatch_id=task_id,
    )
    r2_sess = r2["leader_session_id"]
    assert len({origin_sess, h1_sess, h2_sess, r1_sess, r2_sess}) == 5
    r2_text = enqueued_tasks[-1]["payload"]["payload"]["parts"][0]["text"]
    assert "此前汇报记录:" in r2_text
    assert "已完成 OAuth2 回调和旧 token 兼容。" in r2_text
    assert "refresh token 并发刷新偶发竞态" in r2_text
    # Origin session was NEVER touched by any callback!
    assert [item for item in enqueued_pending if item["node_id"] == "leader"] == []


def test_real_queue_creates_isolated_leader_sessions_without_touching_origin_session(queue_app):  # noqa: F811
    _, app, leader_config_path = queue_app
    core = app.state.test_core
    core.group_tasks = GroupTaskRuntime(core)

    graph_dir = Path(leader_config_path).parent.parent
    member_dir = graph_dir / "member"
    member_dir.mkdir(parents=True, exist_ok=True)
    (member_dir / "config.json").write_text(
        '{"node_id": "member", "DisplayName": "Coder", "type_id": "agent_node", "state": "idle"}\n',
        encoding="utf-8",
    )
    runtime_state_memory_store.replace(str(member_dir / "config.json"), {"state": "idle"})

    repo = GroupRepository(graph_dir)
    GroupMembership(repo).assign_under("member", "node", group_name="RealTeam")

    origin_sess = create_session(leader_config_path, "主线需求会话")["id"]
    _append_turn(leader_config_path, origin_sess, "user", "帮我让 member 修一下登录超时问题。", "u1")

    dispatched = core.group_tasks.dispatch_task(
        "work",
        "node",
        origin_sess,
        DispatchGroupTask(member_id="member", title="修复登录超时", prompt="检查 token 超时逻辑并加单测"),
    )
    task_id = dispatched["task"]["id"]
    member_sess = dispatched["task"]["member_session_id"]

    # Member triggers both a help request and a final report.
    asked = core.group_tasks.ask_leader(
        "work",
        "member",
        AskGroupLeader(task_id=task_id, message="超时阈值是 15s 还是 30s？"),
        member_session_id=member_sess,
        active_dispatch_id=task_id,
    )
    reported = core.group_tasks.report_result(
        "work",
        "member",
        ReportGroupTaskResult(task_id=task_id, status="completed", summary="已修复并补齐单测。"),
        member_session_id=member_sess,
        active_dispatch_id=task_id,
    )

    help_sess = asked["leader_session_id"]
    report_sess = reported["leader_session_id"]
    assert len({origin_sess, help_sess, report_sess}) == 3

    leader_sessions = {s["id"]: s for s in list_sessions(leader_config_path)}
    assert help_sess in leader_sessions
    assert report_sess in leader_sessions
    assert leader_sessions[help_sess]["title"] == "组求助：修复登录超时"
    assert leader_sessions[report_sess]["title"] == "组汇报：修复登录超时"

    # Verify the leader's pending queue items are bound to the two brand-new sessions, NOT origin_sess!
    pending = runtime_state_memory_store.snapshot(leader_config_path).get("pending") or []
    pending_sessions = {item.get("session_id") for item in pending}
    assert help_sess in pending_sessions
    assert report_sess in pending_sessions
    assert origin_sess not in pending_sessions
