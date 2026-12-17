"""Runtime bridge connecting group task dispatches to node queues and leader session feedback."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Literal

from src.agent_groups.contracts import GroupConflict, GroupNotFound, GroupTaskDispatch
from src.agent_groups.delegation import (
    DispatchGroupTask,
    GroupDelegation,
    ListGroupTasks,
    ReportGroupTaskResult,
)
from src.agent_groups.repository import GroupRepository
from src.message_protocol import build_text_envelope
from src.node_storage.node_config_service import read_node_config_optional
from src.node_storage.node_session_store import (
    DEFAULT_SESSION_ID,
    SESSION_NODE_TYPES,
    SessionArchived,
    SessionNotFound,
    live_target,
    read_session,
)
from src.node_storage.node_state_machine import parse_node_state

logger = logging.getLogger(__name__)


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


class GroupTaskRuntime:
    """Executes group delegation commands against AgentPark's node queues and live stores."""

    def __init__(self, core: Any) -> None:
        self.core = core

    def _graph_dir(self, graph_id: str) -> Path:
        safe = self.core.graph_runtime._sanitize_graph_id(graph_id)
        return Path(self.core.graph_runtime._graph_dir(safe))

    def _delegation(self, graph_id: str, *, access_role: str = "developer") -> tuple[Path, GroupRepository, GroupDelegation]:
        graph_dir = self._graph_dir(graph_id)
        repo = GroupRepository(graph_dir, access_role=access_role)
        return graph_dir, repo, GroupDelegation(graph_dir, repo)

    def _publish_groups_changed(self, graph_id: str) -> None:
        events = getattr(self.core, "graph_events", None)
        if events is not None:
            events.publish(graph_id, {"event": "groups_changed"})

    def _node_display_name(self, graph_dir: Path, node_id: str) -> str:
        cfg_path = graph_dir / node_id / "config.json"
        cfg = read_node_config_optional(str(cfg_path)) if cfg_path.is_file() else {}
        if isinstance(cfg, dict):
            name = str(cfg.get("DisplayName") or "").strip()
            if name:
                return name
        return node_id

    def _live_progress(self, graph_id: str, graph_dir: Path, node_id: str, session_id: str) -> dict[str, Any]:
        cfg_path = graph_dir / node_id / "config.json"
        cfg = read_node_config_optional(str(cfg_path)) if cfg_path.is_file() else {}
        if not isinstance(cfg, dict):
            cfg = {}
        live_store, live_key = live_target(self.core, node_id, session_id or DEFAULT_SESSION_ID)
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

    def list_group(self, graph_id: str, actor_id: str, *, session_id: str = DEFAULT_SESSION_ID) -> dict[str, Any]:
        _, repo, delegation = self._delegation(graph_id)
        group = repo.member_group(actor_id)
        if group is None:
            raise GroupNotFound("current node does not belong to any collaboration group")
        return delegation.list_group(group.id, actor_id, session_id=session_id)

    def dispatch_task(
        self,
        graph_id: str,
        leader_id: str,
        leader_session_id: str,
        command: DispatchGroupTask,
        *,
        access_role: Literal["developer", "nondeveloper"] = "developer",
    ) -> dict[str, Any]:
        graph_dir, repo, delegation = self._delegation(graph_id, access_role=access_role)
        group = repo.member_group(leader_id)
        if group is None:
            raise GroupNotFound("current node does not belong to any collaboration group")
        requested_session = str(command.member_session_id or "").strip()
        member_cfg_path = graph_dir / command.member_id / "config.json"
        member_cfg = read_node_config_optional(str(member_cfg_path)) if member_cfg_path.is_file() else {}
        member_supports_sessions = isinstance(member_cfg, dict) and member_cfg.get("type_id") in SESSION_NODE_TYPES
        if requested_session and member_supports_sessions:
            try:
                target_session = read_session(str(member_cfg_path), requested_session, active=True)
            except (SessionNotFound, SessionArchived) as exc:
                raise GroupConflict(
                    f"target member session {requested_session!r} is unavailable ({exc}); "
                    "omit member_session_id to start a new session or pick an active session from listGroup."
                ) from exc
            if target_session.get("group_chat_id"):
                raise GroupConflict("cannot dispatch a group task into a group chat session")
        dispatch = delegation.create_dispatch(
            group.id, leader_id, leader_session_id, command, access_role=access_role,
        )
        leader_name = self._node_display_name(graph_dir, leader_id)
        body = (
            f"[组长任务指派]\n"
            f"任务 ID: {dispatch.id}\n"
            f"任务标题: {dispatch.title}\n"
            f"指派组长: {leader_name} ({leader_id})\n"
            f"回传目标会话: {dispatch.leader_session_id}\n\n"
            f"任务要求:\n{dispatch.prompt}\n\n"
            f"完成后请调用 reportGroupTaskResult(task_id=\"{dispatch.id}\", summary=..., artifacts=...) "
            f"向组长汇报结果；你的最终回复也会作为兜底反馈自动回传到组长对应会话。"
        )
        envelope = build_text_envelope(body, role="user")
        envelope["parts"].append({
            "type": "meta",
            "meta": {"group_task_dispatch": {"group_id": group.id, "dispatch_id": dispatch.id}},
        })
        item = {
            "payload": envelope,
            "source": "group_task",
            "from": leader_id,
            "trace_id": f"group-task-{dispatch.id}",
            "idempotency_key": f"group-task:{dispatch.id}",
            "_access_role": access_role,
        }
        reused_session = False
        try:
            if requested_session and member_supports_sessions:
                enqueued = self.core.node_ops.enqueue_node_instance_pending(
                    dispatch.member_node_id,
                    {**item, "session_id": requested_session},
                    graph_id=graph_id,
                )
                reused_session = True
            else:
                enqueued = self.core.node_ops.enqueue_session_task(
                    dispatch.member_node_id,
                    item,
                    graph_id=graph_id,
                    title=f"组任务：{dispatch.title}"[:120],
                )
        except Exception as exc:
            delegation.record_result(
                group.id,
                dispatch.member_node_id,
                ReportGroupTaskResult(task_id=dispatch.id, status="failed", summary=f"派发失败: {exc}"),
                reported_by_tool=False,
                error=f"{type(exc).__name__}: {exc}",
            )
            raise GroupConflict(f"failed to enqueue task to member {dispatch.member_node_id}: {exc}") from exc
        member_session_id = (
            requested_session
            if reused_session
            else str((enqueued or {}).get("session_id") or DEFAULT_SESSION_ID)
        )
        dispatch = delegation.bind_member_session(dispatch.id, member_session_id)
        self._publish_groups_changed(graph_id)
        if reused_session:
            note = f"任务已续发到组员既有会话 ({member_session_id}) 执行；完成后结果会自动反馈到你当前会话。"
        elif requested_session and not member_supports_sessions:
            note = "该组员节点为单会话模式，任务已派发至其默认会话执行；完成后结果会自动反馈到你当前会话。"
        else:
            note = "任务已派发给组员新建会话异步执行；组员完成后结果会自动反馈到你当前会话，也可以随时调用 listGroupTasks 查看进度。"
        return {
            "ok": True,
            "reused_session": reused_session,
            "task": dispatch.model_dump(),
            "note": note,
        }

    def list_tasks(self, graph_id: str, actor_id: str, command: ListGroupTasks) -> dict[str, Any]:
        graph_dir, repo, delegation = self._delegation(graph_id)
        group = repo.member_group(actor_id)
        if group is None:
            raise GroupNotFound("current node does not belong to any collaboration group")
        return delegation.list_tasks(
            group.id,
            actor_id,
            command,
            live_progress_reader=lambda member_id, sess_id: self._live_progress(graph_id, graph_dir, member_id, sess_id),
        )

    def report_result(
        self,
        graph_id: str,
        member_id: str,
        command: ReportGroupTaskResult,
        *,
        member_session_id: str = "",
        active_dispatch_id: str = "",
        reported_by_tool: bool = True,
        error: str = "",
    ) -> dict[str, Any]:
        graph_dir, repo, delegation = self._delegation(graph_id)
        group = repo.member_group(member_id)
        if group is None:
            raise GroupNotFound("current node does not belong to any collaboration group")
        dispatch, should_deliver = delegation.record_result(
            group.id,
            member_id,
            command,
            member_session_id=member_session_id,
            active_dispatch_id=active_dispatch_id,
            reported_by_tool=reported_by_tool,
            error=error,
        )
        if should_deliver:
            self._deliver_feedback_to_leader(graph_id, graph_dir, delegation, dispatch)
        self._publish_groups_changed(graph_id)
        return {
            "ok": True,
            "task": dispatch.model_dump(),
            "feedback_delivered": should_deliver,
        }

    def mark_turn_started(self, graph_id: str, member_id: str, dispatch_id: str, *, member_session_id: str = "") -> None:
        _, _, delegation = self._delegation(graph_id)
        delegation.mark_running(dispatch_id, member_id, member_session_id=member_session_id)
        self._publish_groups_changed(graph_id)

    def complete_turn_fallback(
        self,
        graph_id: str,
        member_id: str,
        group_id: str,
        dispatch_id: str,
        *,
        reply_text: str = "",
        error: str | None = None,
        member_session_id: str = "",
    ) -> None:
        graph_dir, _, delegation = self._delegation(graph_id)
        status: Literal["completed", "failed"] = "failed" if error else "completed"
        summary = (error or reply_text or "组员已完成任务（无附加文本说明）。").strip()[:32000]
        try:
            dispatch, should_deliver = delegation.record_result(
                group_id,
                member_id,
                ReportGroupTaskResult(task_id=dispatch_id, status=status, summary=summary),
                member_session_id=member_session_id,
                active_dispatch_id=dispatch_id,
                reported_by_tool=False,
                error=error or "",
            )
        except Exception:
            logger.exception("Group task fallback completion failed: graph=%s dispatch=%s", graph_id, dispatch_id)
            return
        if should_deliver:
            self._deliver_feedback_to_leader(graph_id, graph_dir, delegation, dispatch)
        self._publish_groups_changed(graph_id)

    def _deliver_feedback_to_leader(
        self,
        graph_id: str,
        graph_dir: Path,
        delegation: GroupDelegation,
        dispatch: GroupTaskDispatch,
    ) -> None:
        member_name = self._node_display_name(graph_dir, dispatch.member_node_id)
        artifacts_block = ""
        if dispatch.artifacts:
            artifacts_block = "\n产物列表:\n" + "\n".join(f"- {item}" for item in dispatch.artifacts)
        status_label = "已完成" if dispatch.status == "completed" else "执行失败"
        body = (
            f"[组员任务结果反馈]\n"
            f"任务 ID: {dispatch.id}\n"
            f"任务标题: {dispatch.title}\n"
            f"执行组员: {member_name} ({dispatch.member_node_id})\n"
            f"组员会话: {dispatch.member_session_id or DEFAULT_SESSION_ID}\n"
            f"执行状态: {status_label} ({dispatch.status})\n\n"
            f"结果说明:\n{dispatch.result_summary}"
            f"{artifacts_block}"
        )
        envelope = build_text_envelope(body, role="user")
        envelope["parts"].append({
            "type": "meta",
            "meta": {"group_task_feedback": {"group_id": dispatch.group_id, "dispatch_id": dispatch.id}},
        })
        item: dict[str, Any] = {
            "payload": envelope,
            "source": "group_task_feedback",
            "from": dispatch.member_node_id,
            "trace_id": f"group-feedback-{dispatch.id}",
            "idempotency_key": f"group-task-feedback:{dispatch.id}",
            "_access_role": dispatch.access_role,
        }
        leader_cfg_path = graph_dir / dispatch.leader_node_id / "config.json"
        leader_cfg = read_node_config_optional(str(leader_cfg_path)) if leader_cfg_path.is_file() else {}
        if isinstance(leader_cfg, dict) and leader_cfg.get("type_id") in SESSION_NODE_TYPES:
            item["session_id"] = dispatch.leader_session_id or DEFAULT_SESSION_ID
        try:
            self.core.node_ops.enqueue_node_instance_pending(
                dispatch.leader_node_id,
                item,
                graph_id=graph_id,
            )
        except Exception as exc:
            logger.exception(
                "Failed to deliver group task feedback to leader session: graph=%s leader=%s session=%s dispatch=%s",
                graph_id, dispatch.leader_node_id, dispatch.leader_session_id, dispatch.id,
            )
            delegation.mark_feedback_status(dispatch.id, delivered=False, error=f"{type(exc).__name__}: {exc}")
        else:
            delegation.mark_feedback_status(dispatch.id, delivered=True)
