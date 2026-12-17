"""Runtime bridge connecting group task dispatches to node queues and leader session feedback."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Literal
import uuid

from src.agent_groups.contracts import GroupConflict, GroupHelpRequest, GroupNotFound, GroupTaskDispatch
from src.agent_groups.delegation import (
    AskGroupLeader,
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
from .group_task_messages import (
    build_feedback_queue_item,
    build_help_queue_item,
    format_dispatch_body,
    format_leader_reply_body,
)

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
        leader_name = self._node_display_name(graph_dir, leader_id)
        resumed_waiting = False
        dispatch: GroupTaskDispatch | None = None
        if requested_session and member_supports_sessions:
            dispatch = delegation.resume_waiting_dispatch(
                group.id, leader_id, leader_session_id,
                command.member_id, requested_session, command.prompt,
            )
            resumed_waiting = dispatch is not None
        if dispatch is None:
            dispatch = delegation.create_dispatch(
                group.id, leader_id, leader_session_id, command, access_role=access_role,
            )
            body = format_dispatch_body(dispatch, leader_name=leader_name)
            trace_id = f"group-task-{dispatch.id}"
            idempotency_key = f"group-task:{dispatch.id}"
        else:
            body = format_leader_reply_body(
                dispatch, leader_name=leader_name, title=command.title, prompt=command.prompt,
            )
            resume_token = uuid.uuid4().hex[:8]
            trace_id = f"group-task-resume-{dispatch.id}-{resume_token}"
            idempotency_key = f"group-task-resume:{dispatch.id}:{resume_token}"
        envelope = build_text_envelope(body, role="user")
        envelope["parts"].append({
            "type": "meta",
            "meta": {"group_task_dispatch": {"group_id": group.id, "dispatch_id": dispatch.id}},
        })
        item = {
            "payload": envelope,
            "source": "group_task",
            "from": leader_id,
            "trace_id": trace_id,
            "idempotency_key": idempotency_key,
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
            if not resumed_waiting:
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
        if not resumed_waiting:
            dispatch = delegation.bind_member_session(dispatch.id, member_session_id)
        self._publish_groups_changed(graph_id)
        if resumed_waiting:
            note = f"协助回复已送达组员既有会话 ({member_session_id})，原任务 ({dispatch.id}) 已恢复继续执行。"
        elif reused_session:
            note = f"任务已续发到组员既有会话 ({member_session_id}) 执行；完成后结果会自动反馈到你当前会话。"
        elif requested_session and not member_supports_sessions:
            note = "该组员节点为单会话模式，任务已派发至其默认会话执行；完成后结果会自动反馈到你当前会话。"
        else:
            note = "任务已派发给组员新建会话异步执行；组员完成后结果会自动反馈到你当前会话，也可以随时调用 listGroupTasks 查看进度。"
        return {
            "ok": True,
            "reused_session": reused_session,
            "resumed_task": resumed_waiting,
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

    def ask_leader(
        self,
        graph_id: str,
        member_id: str,
        command: AskGroupLeader,
        *,
        member_session_id: str = "",
        active_dispatch_id: str = "",
    ) -> dict[str, Any]:
        graph_dir, repo, delegation = self._delegation(graph_id)
        group = repo.member_group(member_id)
        if group is None:
            raise GroupNotFound("current node does not belong to any collaboration group")
        group, dispatch, help_request = delegation.record_help_request(
            group.id,
            member_id,
            command,
            member_session_id=member_session_id,
            active_dispatch_id=active_dispatch_id,
        )
        leader_id = str(group.leader_id or "").strip()
        leader_session_id = (dispatch.leader_session_id if dispatch is not None else "") or DEFAULT_SESSION_ID
        resolved_member_session = member_session_id or (dispatch.member_session_id if dispatch is not None else "") or DEFAULT_SESSION_ID
        delivered = self._deliver_help_to_leader(
            graph_id=graph_id,
            graph_dir=graph_dir,
            group_id=group.id,
            leader_id=leader_id,
            leader_session_id=leader_session_id,
            member_id=member_id,
            member_session_id=resolved_member_session,
            help_request=help_request,
            dispatch=dispatch,
        )
        self._publish_groups_changed(graph_id)
        note = (
            "求助消息已发送给组长；当前任务保持进行中并等待组长回复，你可以直接结束本轮，组长回复会自动送到你当前会话。"
            if command.pause_for_reply
            else "求助消息已异步发送给组长；当前任务继续进行，你可以先处理其他步骤。"
        )
        return {
            "ok": True,
            "leader_id": leader_id,
            "leader_session_id": leader_session_id,
            "delivered": delivered,
            "help_request": help_request.model_dump(),
            "task": dispatch.model_dump() if dispatch is not None else None,
            "note": note,
        }

    def _attach_leader_session(self, graph_dir: Path, leader_id: str, leader_session_id: str, item: dict[str, Any]) -> None:
        leader_cfg_path = graph_dir / leader_id / "config.json"
        leader_cfg = read_node_config_optional(str(leader_cfg_path)) if leader_cfg_path.is_file() else {}
        if isinstance(leader_cfg, dict) and leader_cfg.get("type_id") in SESSION_NODE_TYPES:
            item["session_id"] = leader_session_id or DEFAULT_SESSION_ID

    def _deliver_help_to_leader(
        self,
        *,
        graph_id: str,
        graph_dir: Path,
        group_id: str,
        leader_id: str,
        leader_session_id: str,
        member_id: str,
        member_session_id: str,
        help_request: GroupHelpRequest,
        dispatch: GroupTaskDispatch | None,
    ) -> bool:
        member_name = self._node_display_name(graph_dir, member_id)
        item = build_help_queue_item(
            group_id=group_id,
            member_name=member_name,
            member_id=member_id,
            member_session_id=member_session_id,
            help_request=help_request,
            dispatch=dispatch,
        )
        self._attach_leader_session(graph_dir, leader_id, leader_session_id, item)
        try:
            self.core.node_ops.enqueue_node_instance_pending(leader_id, item, graph_id=graph_id)
        except Exception:
            logger.exception(
                "Failed to deliver group help request to leader: graph=%s leader=%s session=%s help=%s",
                graph_id, leader_id, leader_session_id, help_request.id,
            )
            return False
        return True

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
        item = build_feedback_queue_item(dispatch, member_name=member_name)
        self._attach_leader_session(graph_dir, dispatch.leader_node_id, dispatch.leader_session_id, item)
        try:
            self.core.node_ops.enqueue_node_instance_pending(dispatch.leader_node_id, item, graph_id=graph_id)
        except Exception as exc:
            logger.exception(
                "Failed to deliver group task feedback to leader session: graph=%s leader=%s session=%s dispatch=%s",
                graph_id, dispatch.leader_node_id, dispatch.leader_session_id, dispatch.id,
            )
            delegation.mark_feedback_status(dispatch.id, delivered=False, error=f"{type(exc).__name__}: {exc}")
        else:
            delegation.mark_feedback_status(dispatch.id, delivered=True)
