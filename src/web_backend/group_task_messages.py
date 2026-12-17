"""Prompt and notification message formatters for group task delegation and mid-task help."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from src.agent_groups.contracts import GroupHelpRequest, GroupTaskDispatch
from src.message_protocol import build_text_envelope
from src.node_storage.node_config_service import read_node_config_optional
from src.node_storage.node_session_store import DEFAULT_SESSION_ID, live_target
from src.node_storage.node_state_machine import parse_node_state


def extract_group_task_meta(envelope: dict[str, Any] | None) -> dict[str, str] | None:
    if not isinstance(envelope, dict):
        return None
    for part in envelope.get("parts") or []:
        if not isinstance(part, dict) or part.get("type") != "meta":
            continue
        meta = part.get("meta")
        if isinstance(meta, dict) and isinstance(meta.get("group_task_dispatch"), dict):
            raw = meta["group_task_dispatch"]
            group_id = str(raw.get("group_id") or "").strip()
            dispatch_id = str(raw.get("dispatch_id") or "").strip()
            if group_id and dispatch_id:
                return {"group_id": group_id, "dispatch_id": dispatch_id}
    return None


def read_node_display_name(graph_dir: Path, node_id: str) -> str:
    cfg_path = graph_dir / node_id / "config.json"
    cfg = read_node_config_optional(str(cfg_path)) if cfg_path.is_file() else {}
    if isinstance(cfg, dict):
        name = str(cfg.get("DisplayName") or "").strip()
        if name:
            return name
    return node_id


def read_member_live_progress(core: Any, graph_id: str, graph_dir: Path, node_id: str, session_id: str) -> dict[str, Any]:
    cfg_path = graph_dir / node_id / "config.json"
    cfg = read_node_config_optional(str(cfg_path)) if cfg_path.is_file() else {}
    if not isinstance(cfg, dict):
        cfg = {}
    live_store, live_key = live_target(core, node_id, session_id or DEFAULT_SESSION_ID)
    live = live_store.get(graph_id, live_key) or {}
    live_text = str(live.get("text") or "").strip()
    if len(live_text) > 1500:
        live_text = "..." + live_text[-1500:]
    pending = cfg.get("pending")
    return {
        "state": parse_node_state(cfg.get("state")),
        "pending_count": len(pending) if isinstance(pending, list) else 0,
        "live_output_preview": live_text,
        "last_run_at": str(cfg.get("last_run_at") or ""),
    }


def format_dispatch_body(dispatch: GroupTaskDispatch, *, leader_name: str) -> str:
    return (
        f"[组长任务指派]\n"
        f"任务 ID: {dispatch.id}\n"
        f"任务标题: {dispatch.title}\n"
        f"指派组长: {leader_name} ({dispatch.leader_node_id})\n"
        f"回传目标会话: {dispatch.leader_session_id}\n\n"
        f"任务要求:\n{dispatch.prompt}\n\n"
        f"执行过程中如遇到卡点、异常需要组长协助，请调用 askGroupLeader(message=..., task_id=\"{dispatch.id}\", "
        f"pause_for_reply=true|false, artifacts=...) 中途向组长求助（不会关闭当前任务）。\n"
        f"完成后、测试失败或遇到无法继续的异常时，必须显式调用 reportGroupTaskResult(task_id=\"{dispatch.id}\", "
        f"status=\"completed\"|\"failed\", summary=..., artifacts=...) 向组长汇报核心结果与异常原因。\n"
        f"注意：普通聊天回复不会自动转发给组长，只有调用 askGroupLeader 或 reportGroupTaskResult 组长才会收到。"
    )


def format_leader_reply_body(
    dispatch: GroupTaskDispatch,
    *,
    leader_name: str,
    title: str,
    prompt: str,
) -> str:
    return (
        f"[组长协助回复]\n"
        f"任务 ID: {dispatch.id}\n"
        f"原任务标题: {dispatch.title}\n"
        f"回复标题: {title}\n"
        f"组长: {leader_name} ({dispatch.leader_node_id})\n"
        f"回传目标会话: {dispatch.leader_session_id}\n\n"
        f"组长回复与继续指示:\n{prompt}\n\n"
        f"如再次遇到卡点可继续调用 askGroupLeader(task_id=\"{dispatch.id}\", message=...)；"
        f"任务完成后请调用 reportGroupTaskResult(task_id=\"{dispatch.id}\", summary=..., artifacts=...) 汇报最终结果。"
    )


def format_help_request_body(
    *,
    member_name: str,
    member_id: str,
    member_session_id: str,
    help_request: GroupHelpRequest,
    dispatch: GroupTaskDispatch | None,
) -> str:
    artifacts_block = ""
    if help_request.artifacts:
        artifacts_block = "\n相关产物/路径:\n" + "\n".join(f"- {item}" for item in help_request.artifacts)
    state_note = (
        "任务仍保持 running（组员已暂停本轮等待你的协助回复）"
        if help_request.pause_for_reply
        else "任务仍保持 running（组员正在继续推进其余工作，请求你并行协助）"
    )
    task_lines = (
        f"任务 ID: {dispatch.id}\n任务标题: {dispatch.title}\n"
        if dispatch is not None
        else "关联任务: 无（组员主动发起求助）\n"
    )
    sess = member_session_id or DEFAULT_SESSION_ID
    return (
        f"[组员中途求助]\n"
        f"{task_lines}"
        f"求助 ID: {help_request.id}\n"
        f"求助组员: {member_name} ({member_id})\n"
        f"组员会话: {sess}\n"
        f"当前状态: {state_note}\n\n"
        f"求助内容:\n{help_request.message}"
        f"{artifacts_block}\n\n"
        f"处理完成后，请调用 dispatchGroupTask(member_id=\"{member_id}\", "
        f"member_session_id=\"{sess}\", title=..., prompt=...) "
        f"向该组员会话回复协助结果以继续推进原任务。"
    )


def format_feedback_body(dispatch: GroupTaskDispatch, *, member_name: str) -> str:
    artifacts_block = ""
    if dispatch.artifacts:
        artifacts_block = "\n产物列表:\n" + "\n".join(f"- {item}" for item in dispatch.artifacts)
    status_label = "已完成" if dispatch.status == "completed" else "执行失败"
    return (
        f"[组员任务结果反馈]\n"
        f"任务 ID: {dispatch.id}\n"
        f"任务标题: {dispatch.title}\n"
        f"执行组员: {member_name} ({dispatch.member_node_id})\n"
        f"组员会话: {dispatch.member_session_id or DEFAULT_SESSION_ID}\n"
        f"执行状态: {status_label} ({dispatch.status})\n\n"
        f"结果说明:\n{dispatch.result_summary}"
        f"{artifacts_block}"
    )


def build_help_queue_item(
    *,
    group_id: str,
    member_name: str,
    member_id: str,
    member_session_id: str,
    help_request: GroupHelpRequest,
    dispatch: GroupTaskDispatch | None,
) -> dict[str, Any]:
    body = format_help_request_body(
        member_name=member_name,
        member_id=member_id,
        member_session_id=member_session_id,
        help_request=help_request,
        dispatch=dispatch,
    )
    envelope = build_text_envelope(body, role="user")
    envelope["parts"].append({
        "type": "meta",
        "meta": {
            "group_task_help": {
                "group_id": group_id,
                "dispatch_id": dispatch.id if dispatch is not None else "",
                "help_id": help_request.id,
                "member_id": member_id,
                "member_session_id": member_session_id,
            }
        },
    })
    return {
        "payload": envelope,
        "source": "group_task_help",
        "from": member_id,
        "trace_id": f"group-help-{help_request.id}",
        "idempotency_key": f"group-task-help:{help_request.id}",
        "_access_role": dispatch.access_role if dispatch is not None else "developer",
    }


def build_feedback_queue_item(
    dispatch: GroupTaskDispatch,
    *,
    member_name: str,
    report_key: str = "",
) -> dict[str, Any]:
    body = format_feedback_body(dispatch, member_name=member_name)
    envelope = build_text_envelope(body, role="user")
    envelope["parts"].append({
        "type": "meta",
        "meta": {"group_task_feedback": {"group_id": dispatch.group_id, "dispatch_id": dispatch.id}},
    })
    suffix = f"-{report_key}" if report_key else ""
    key_suffix = f":{report_key}" if report_key else ""
    return {
        "payload": envelope,
        "source": "group_task_feedback",
        "from": dispatch.member_node_id,
        "trace_id": f"group-feedback-{dispatch.id}{suffix}",
        "idempotency_key": f"group-task-feedback:{dispatch.id}{key_suffix}",
        "_access_role": dispatch.access_role,
    }
