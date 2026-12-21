"""Simplified leader/member group inspection, task dispatch, and result reporting."""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import Field

from .contracts import (
    Contract,
    DispatchStatus,
    GroupConflict,
    GroupNotFound,
    GroupPermissionError,
    GroupTaskDispatch,
    Identifier,
    Text,
    Title,
)
from .delegation_help import AskGroupLeader, record_help_request, resume_waiting_dispatch
from .member_inspection import inspect_group_members, inspect_node_groups
from .repository import GroupRepository, timestamp


class DispatchGroupTask(Contract):
    member_id: Identifier
    title: Title
    prompt: Text
    member_session_id: Identifier | None = Field(
        default=None,
        description="Optional existing session_id on the member node to continue/follow up in; omit to start a fresh task session.",
    )


class ListGroupTasks(Contract):
    task_id: Identifier | None = None
    member_id: Identifier | None = None
    status: DispatchStatus | None = None
    limit: int = Field(default=20, ge=1, le=50)


class ReportGroupTaskResult(Contract):
    task_id: Identifier | None = None
    status: Literal["completed", "failed"] = "completed"
    summary: Text
    artifacts: list[str] = Field(default_factory=list, max_length=50)


class GroupDelegation:
    """Domain operations for leader task dispatch, progress inspection, and member feedback."""

    def __init__(self, graph_dir: Path, repository: GroupRepository):
        self.graph_dir = graph_dir
        self.repo = repository

    def list_group(self, group_id: str, actor_id: str, *, session_id: str = "default") -> dict[str, Any]:
        return inspect_group_members(self.graph_dir, self.repo, group_id, actor_id, actor_session_id=session_id)

    def list_node_group(self, actor_id: str, *, session_id: str = "default") -> dict[str, Any]:
        return inspect_node_groups(self.graph_dir, self.repo, actor_id, actor_session_id=session_id)

    def create_dispatch(
        self,
        group_id: str,
        leader_id: str,
        leader_session_id: str,
        command: DispatchGroupTask,
        *,
        access_role: Literal["developer", "nondeveloper"] = "developer",
    ) -> GroupTaskDispatch:
        now = timestamp()
        with self.repo.transaction() as db:
            group = self.repo.read(db, group_id, leader_id)
            if group.kind != "board":
                raise GroupConflict("group task dispatch requires a collaboration group")
            if group.leader_id != leader_id:
                raise GroupPermissionError("only the group leader can dispatch tasks to members")
            if command.member_id == leader_id:
                raise GroupConflict("cannot dispatch a group task to yourself")
            if command.member_id not in {member.node_id for member in group.members}:
                raise GroupPermissionError("target member is not in your group")
            dispatch = GroupTaskDispatch(
                id=uuid.uuid4().hex,
                group_id=group.id,
                leader_node_id=leader_id,
                leader_session_id=str(leader_session_id or "default").strip() or "default",
                member_node_id=command.member_id,
                title=command.title,
                prompt=command.prompt,
                status="queued",
                access_role=access_role,
                created_at=now,
                updated_at=now,
            )
            self.repo.save_dispatch(db, dispatch)
            self.repo.event(
                db, group, "group_task_dispatched", leader_id,
                {"dispatch_id": dispatch.id, "member_node_id": dispatch.member_node_id,
                 "leader_session_id": dispatch.leader_session_id, "title": dispatch.title},
                recipients=[],
            )
            return dispatch

    def bind_member_session(self, dispatch_id: str, member_session_id: str) -> GroupTaskDispatch:
        with self.repo.transaction() as db:
            dispatch = self.repo.read_dispatch(db, dispatch_id)
            dispatch.member_session_id = str(member_session_id or "default").strip() or "default"
            dispatch.updated_at = timestamp()
            return self.repo.save_dispatch(db, dispatch)

    def mark_running(self, dispatch_id: str, member_id: str, *, member_session_id: str = "") -> GroupTaskDispatch | None:
        with self.repo.transaction() as db:
            try:
                dispatch = self.repo.read_dispatch(db, dispatch_id)
            except GroupNotFound:
                return None
            if dispatch.member_node_id != member_id or dispatch.status in ("completed", "failed", "cancelled"):
                return dispatch
            now = timestamp()
            dispatch.status = "running"
            dispatch.started_at = dispatch.started_at or now
            if member_session_id:
                dispatch.member_session_id = member_session_id
            dispatch.updated_at = now
            return self.repo.save_dispatch(db, dispatch)

    def list_tasks(
        self,
        group_id: str,
        actor_id: str,
        command: ListGroupTasks,
        *,
        live_progress_reader: Callable[[str, str], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        group = self.repo.get(group_id, actor_id)
        is_leader = group.leader_id == actor_id
        if not is_leader and command.member_id and command.member_id != actor_id:
            raise GroupPermissionError("only the group leader can inspect other members' tasks")
        if command.task_id is not None:
            with self.repo.connect() as db:
                dispatch = self.repo.read_dispatch(db, command.task_id)
            if dispatch.group_id != group.id:
                raise GroupNotFound("group task dispatch not found")
            if not is_leader and dispatch.member_node_id != actor_id:
                raise GroupPermissionError("only the group leader can inspect other members' tasks")
            items = [dispatch]
        else:
            effective_member = command.member_id if is_leader else actor_id
            items = self.repo.list_dispatches(
                group.id, member_id=effective_member, status=command.status, limit=command.limit,
            )
        enriched = []
        for item in items:
            entry = item.model_dump()
            if item.status in ("queued", "running") and live_progress_reader is not None:
                entry["live"] = live_progress_reader(item.member_node_id, item.member_session_id or "default")
            enriched.append(entry)
        return {"group_id": group.id, "leader_id": group.leader_id, "tasks": enriched, "count": len(enriched)}

    def list_node_tasks(
        self,
        actor_id: str,
        command: ListGroupTasks,
        *,
        live_progress_reader: Callable[[str, str], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        led_group, parent_group = self.repo.node_group_roles(actor_id)
        if led_group is None and parent_group is None:
            raise GroupNotFound("current node does not belong to any collaboration group")
        if led_group is None:
            return self.list_tasks(parent_group.id, actor_id, command, live_progress_reader=live_progress_reader)
        if parent_group is None:
            return self.list_tasks(led_group.id, actor_id, command, live_progress_reader=live_progress_reader)
        if command.task_id is not None:
            with self.repo.connect() as db:
                dispatch = self.repo.read_dispatch(db, command.task_id)
            if dispatch.group_id == led_group.id:
                return self.list_tasks(led_group.id, actor_id, command, live_progress_reader=live_progress_reader)
            if dispatch.group_id == parent_group.id:
                return self.list_tasks(parent_group.id, actor_id, command, live_progress_reader=live_progress_reader)
            raise GroupNotFound("group task dispatch not found")
        if command.member_id == actor_id:
            return self.list_tasks(parent_group.id, actor_id, command, live_progress_reader=live_progress_reader)
        result = self.list_tasks(led_group.id, actor_id, command, live_progress_reader=live_progress_reader)
        if command.member_id is None:
            assigned = self.list_tasks(
                parent_group.id,
                actor_id,
                ListGroupTasks(status=command.status, limit=command.limit),
                live_progress_reader=live_progress_reader,
            )
            result["parent_group_id"] = parent_group.id
            result["parent_leader_id"] = parent_group.leader_id
            result["assigned_tasks"] = assigned["tasks"]
        return result

    def latest_session_dispatch(
        self,
        group_id: str,
        member_id: str,
        member_session_id: str,
        *,
        active_only: bool = False,
    ) -> GroupTaskDispatch | None:
        session = str(member_session_id or "").strip()
        if not session:
            return None
        status_clause = "AND status IN ('running','queued')" if active_only else ""
        with self.repo.connect() as db:
            row = db.execute(
                f"""SELECT document FROM group_dispatches
                   WHERE group_id=? AND member_node_id=? AND member_session_id=? {status_clause}
                   ORDER BY created_at DESC LIMIT 1""",
                (group_id, member_id, session),
            ).fetchone()
        return GroupTaskDispatch.model_validate_json(row["document"]) if row else None

    def mark_cancelled(
        self,
        group_id: str,
        member_id: str,
        dispatch_id: str,
        *,
        reason: str = "",
    ) -> GroupTaskDispatch | None:
        with self.repo.transaction() as db:
            try:
                dispatch = self.repo.read_dispatch(db, dispatch_id)
            except GroupNotFound:
                return None
            if (
                dispatch.group_id != group_id
                or dispatch.member_node_id != member_id
                or dispatch.reported_by_tool
                or dispatch.status in ("completed", "failed", "cancelled")
            ):
                return dispatch
            now = timestamp()
            dispatch.status = "cancelled"
            dispatch.waiting_for_leader = False
            dispatch.error = (reason or "cancelled")[:8000]
            dispatch.updated_at = now
            dispatch.completed_at = dispatch.completed_at or now
            return self.repo.save_dispatch(db, dispatch)

    def record_result(
        self,
        group_id: str,
        member_id: str,
        command: ReportGroupTaskResult,
        *,
        member_session_id: str = "",
        active_dispatch_id: str = "",
        reported_by_tool: bool = True,
        error: str = "",
    ) -> tuple[GroupTaskDispatch, bool]:
        """Record a task result; returns (dispatch, should_deliver_feedback)."""
        with self.repo.transaction() as db:
            group = self.repo.read(db, group_id, member_id)
            target_id = command.task_id or active_dispatch_id or None
            if target_id:
                dispatch = self.repo.read_dispatch(db, target_id)
                if dispatch.group_id != group.id:
                    raise GroupNotFound("group task dispatch not found")
            else:
                rows = db.execute(
                    """SELECT document FROM group_dispatches
                       WHERE group_id=? AND member_node_id=? AND status IN ('running','queued')
                       ORDER BY created_at DESC""",
                    (group.id, member_id),
                ).fetchall()
                candidates = [GroupTaskDispatch.model_validate_json(row["document"]) for row in rows]
                if member_session_id:
                    matched = [item for item in candidates if item.member_session_id == member_session_id]
                    if matched:
                        candidates = matched
                if candidates:
                    if len(candidates) > 1:
                        raise GroupConflict("multiple active group tasks found; specify task_id explicitly")
                    dispatch = candidates[0]
                elif reported_by_tool:
                    # Allow explicit follow-up / anomaly reports in the same member session even after prior reports.
                    fallback_row = None
                    if member_session_id:
                        fallback_row = db.execute(
                            """SELECT document FROM group_dispatches
                               WHERE group_id=? AND member_node_id=? AND member_session_id=?
                               ORDER BY created_at DESC LIMIT 1""",
                            (group.id, member_id, member_session_id),
                        ).fetchone()
                    if fallback_row is None:
                        fallback_row = db.execute(
                            """SELECT document FROM group_dispatches
                               WHERE group_id=? AND member_node_id=?
                               ORDER BY created_at DESC LIMIT 1""",
                            (group.id, member_id),
                        ).fetchone()
                    if fallback_row is None:
                        raise GroupNotFound("no group task found for this member")
                    dispatch = GroupTaskDispatch.model_validate_json(fallback_row["document"])
                else:
                    raise GroupNotFound("no active group task found for this member")
            if dispatch.member_node_id != member_id:
                raise GroupPermissionError("only the assigned member can report this task's result")
            if not reported_by_tool and (dispatch.reported_by_tool or dispatch.feedback_delivered):
                return dispatch, False
            now = timestamp()
            dispatch.status = command.status
            dispatch.waiting_for_leader = False
            dispatch.result_summary = command.summary
            dispatch.artifacts = [item.strip() for item in command.artifacts if isinstance(item, str) and item.strip()]
            if error:
                dispatch.error = error[:8000]
            elif command.status == "failed":
                dispatch.error = command.summary[:8000]
            else:
                dispatch.error = ""
            if reported_by_tool:
                dispatch.reported_by_tool = True
            dispatch.completed_at = now
            dispatch.updated_at = now
            self.repo.save_dispatch(db, dispatch)
            should_deliver = True if reported_by_tool else not dispatch.feedback_delivered
            self.repo.event(
                db, group, "group_task_reported", member_id,
                {"dispatch_id": dispatch.id, "status": dispatch.status, "title": dispatch.title,
                 "leader_node_id": dispatch.leader_node_id, "leader_session_id": dispatch.leader_session_id},
                recipients=[],
            )
            return dispatch, should_deliver

    def mark_feedback_status(self, dispatch_id: str, *, delivered: bool, error: str = "") -> GroupTaskDispatch | None:
        with self.repo.transaction() as db:
            try:
                dispatch = self.repo.read_dispatch(db, dispatch_id)
            except GroupNotFound:
                return None
            dispatch.feedback_delivered = delivered
            dispatch.feedback_error = error[:8000] if error else ""
            dispatch.updated_at = timestamp()
            return self.repo.save_dispatch(db, dispatch)

    def record_help_request(self, group_id: str, member_id: str, command: AskGroupLeader, *,
                            member_session_id: str = "", active_dispatch_id: str = ""):
        return record_help_request(
            self.repo, group_id, member_id, command,
            member_session_id=member_session_id, active_dispatch_id=active_dispatch_id,
        )

    def resume_waiting_dispatch(self, group_id: str, leader_id: str, leader_session_id: str,
                                member_id: str, member_session_id: str, reply_prompt: str):
        return resume_waiting_dispatch(
            self.repo, group_id, leader_id, leader_session_id, member_id, member_session_id, reply_prompt,
        )
