"""Simplified leader/member group inspection, task dispatch, and result reporting."""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import Field

from .contracts import (
    Contract,
    DEFAULT_MAX_REWORK_ROUNDS,
    DiffRange,
    DispatchStatus,
    GroupConflict,
    GroupNotFound,
    GroupPermissionError,
    GroupTaskDispatch,
    HARD_MAX_REWORK_ROUNDS,
    Identifier,
    ReviewVerdict,
    Text,
    Title,
)
from .delegation_help import (
    AskGroupLeader,
    record_help_callback_session,
    record_help_request,
    record_node_help_request,
    resume_waiting_dispatch,
)
from .delegation_results import (
    ReportGroupTaskResult,
    mark_dispatch_feedback_status,
    record_group_result,
    record_node_task_result,
)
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
    rework_of_task_id: Identifier | None = None
    max_rework_rounds: int = Field(default=DEFAULT_MAX_REWORK_ROUNDS, ge=0, le=HARD_MAX_REWORK_ROUNDS)
    diff_range: DiffRange | None = None


class ListGroupTasks(Contract):
    task_id: Identifier | None = None
    member_id: Identifier | None = None
    status: DispatchStatus | None = None
    limit: int = Field(default=20, ge=1, le=50)


class GroupDelegation:
    """Domain operations for leader task dispatch, progress inspection, and member feedback."""

    def __init__(self, graph_dir: Path, repository: GroupRepository):
        self.graph_dir = graph_dir
        self.repo = repository

    def list_group(self, group_id: str, actor_id: str, *, session_id: str = "default") -> dict[str, Any]:
        return inspect_group_members(self.graph_dir, self.repo, group_id, actor_id, actor_session_id=session_id)

    def list_node_group(
        self,
        actor_id: str,
        *,
        session_id: str = "default",
        active_dispatch_id: str = "",
    ) -> dict[str, Any]:
        return inspect_node_groups(
            self.graph_dir,
            self.repo,
            actor_id,
            actor_session_id=session_id,
            active_dispatch_id=active_dispatch_id,
        )

    def create_dispatch(
        self,
        group_id: str,
        leader_id: str,
        leader_session_id: str,
        command: DispatchGroupTask,
        *,
        access_role: Literal["developer", "nondeveloper"] = "developer",
        origin_leader_message_id: str = "",
        origin_context_excerpt: str = "",
        parent_dispatch_id: str = "",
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
            from .review_contracts import resolve_rework_bounds
            rework_round, max_rework_rounds, resolved_parent = resolve_rework_bounds(
                self.repo, db, group_id=group.id,
                rework_of_task_id=command.rework_of_task_id,
                requested_max_rework_rounds=command.max_rework_rounds,
            )
            effective_parent = resolved_parent or str(parent_dispatch_id or "").strip()[:160]
            dispatch = GroupTaskDispatch(
                id=uuid.uuid4().hex,
                group_id=group.id,
                leader_node_id=leader_id,
                leader_session_id=str(leader_session_id or "default").strip() or "default",
                origin_leader_message_id=str(origin_leader_message_id or "").strip()[:160],
                origin_context_excerpt=str(origin_context_excerpt or "").strip()[:16000],
                parent_dispatch_id=effective_parent,
                member_node_id=command.member_id,
                title=command.title,
                prompt=command.prompt,
                status="queued",
                rework_round=rework_round,
                max_rework_rounds=max_rework_rounds,
                diff_range=command.diff_range,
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
        enriched = self._enrich_dispatches(items, live_progress_reader)
        return {"group_id": group.id, "leader_id": group.leader_id, "tasks": enriched, "count": len(enriched)}

    def _enrich_dispatches(
        self,
        items: list[GroupTaskDispatch],
        live_progress_reader: Callable[[str, str], dict[str, Any]] | None,
    ) -> list[dict[str, Any]]:
        enriched = []
        for item in items:
            entry = item.model_dump()
            if item.status in ("queued", "running") and live_progress_reader is not None:
                entry["live"] = live_progress_reader(item.member_node_id, item.member_session_id or "default")
            enriched.append(entry)
        return enriched

    def _list_member_tasks_across_groups(
        self,
        groups: list,
        actor_id: str,
        command: ListGroupTasks,
        *,
        live_progress_reader: Callable[[str, str], dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        if command.member_id and command.member_id != actor_id:
            raise GroupPermissionError("only the group leader can inspect other members' tasks")
        collected: list[GroupTaskDispatch] = []
        for group in groups:
            collected.extend(
                self.repo.list_dispatches(
                    group.id, member_id=actor_id, status=command.status, limit=command.limit,
                )
            )
        collected.sort(key=lambda item: item.created_at, reverse=True)
        return self._enrich_dispatches(collected[: command.limit], live_progress_reader)

    def list_node_tasks(
        self,
        actor_id: str,
        command: ListGroupTasks,
        *,
        live_progress_reader: Callable[[str, str], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        led_group, parent_groups = self.repo.node_group_roles(actor_id)
        if led_group is None and not parent_groups:
            raise GroupNotFound("current node does not belong to any collaboration group")
        parent_ids = {group.id for group in parent_groups}
        if command.task_id is not None:
            with self.repo.connect() as db:
                dispatch = self.repo.read_dispatch(db, command.task_id)
            if led_group is not None and dispatch.group_id == led_group.id:
                return self.list_tasks(led_group.id, actor_id, command, live_progress_reader=live_progress_reader)
            if dispatch.group_id in parent_ids:
                return self.list_tasks(dispatch.group_id, actor_id, command, live_progress_reader=live_progress_reader)
            raise GroupNotFound("group task dispatch not found")
        if led_group is None or command.member_id == actor_id:
            if not parent_groups:
                return self.list_tasks(led_group.id, actor_id, command, live_progress_reader=live_progress_reader)
            if len(parent_groups) == 1:
                return self.list_tasks(parent_groups[0].id, actor_id, command, live_progress_reader=live_progress_reader)
            enriched = self._list_member_tasks_across_groups(
                parent_groups, actor_id, command, live_progress_reader=live_progress_reader,
            )
            return {
                "group_id": parent_groups[0].id,
                "leader_id": parent_groups[0].leader_id,
                "parent_groups": [
                    {"group_id": g.id, "group_name": g.name, "leader_id": g.leader_id}
                    for g in parent_groups
                ],
                "tasks": enriched,
                "count": len(enriched),
            }
        if not parent_groups:
            return self.list_tasks(led_group.id, actor_id, command, live_progress_reader=live_progress_reader)
        result = self.list_tasks(led_group.id, actor_id, command, live_progress_reader=live_progress_reader)
        if command.member_id is None:
            assigned_tasks = self._list_member_tasks_across_groups(
                parent_groups,
                actor_id,
                ListGroupTasks(status=command.status, limit=command.limit),
                live_progress_reader=live_progress_reader,
            )
            result["parent_group_id"] = parent_groups[0].id
            result["parent_leader_id"] = parent_groups[0].leader_id
            result["parent_groups"] = [
                {"group_id": g.id, "group_name": g.name, "leader_id": g.leader_id}
                for g in parent_groups
            ]
            result["assigned_tasks"] = assigned_tasks
        return result

    def latest_session_dispatch(
        self,
        group_id: str,
        member_id: str,
        member_session_id: str,
        *,
        active_only: bool = False,
    ) -> GroupTaskDispatch | None:
        return self.latest_session_dispatch_across_groups(
            [group_id], member_id, member_session_id, active_only=active_only,
        )

    def latest_session_dispatch_across_groups(
        self,
        group_ids: list[str],
        member_id: str,
        member_session_id: str,
        *,
        active_only: bool = False,
    ) -> GroupTaskDispatch | None:
        session = str(member_session_id or "").strip()
        if not session or not group_ids:
            return None
        placeholders = ",".join("?" for _ in group_ids)
        status_clause = "AND status IN ('running','queued')" if active_only else ""
        with self.repo.connect() as db:
            row = db.execute(
                f"""SELECT document FROM group_dispatches
                   WHERE group_id IN ({placeholders}) AND member_node_id=? AND member_session_id=? {status_clause}
                   ORDER BY created_at DESC LIMIT 1""",
                (*group_ids, member_id, session),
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

    def record_result(self, group_id: str, member_id: str, command: ReportGroupTaskResult, *,
                      member_session_id: str = "", active_dispatch_id: str = "",
                      reported_by_tool: bool = True, error: str = "") -> tuple[GroupTaskDispatch, bool]:
        return record_group_result(
            self.repo, group_id, member_id, command, member_session_id=member_session_id,
            active_dispatch_id=active_dispatch_id, reported_by_tool=reported_by_tool, error=error,
        )

    def record_node_result(self, member_id: str, command: ReportGroupTaskResult, *,
                           member_session_id: str = "", active_dispatch_id: str = "",
                           reported_by_tool: bool = True, error: str = "") -> tuple[GroupTaskDispatch, bool]:
        return record_node_task_result(
            self.repo, member_id, command, member_session_id=member_session_id,
            active_dispatch_id=active_dispatch_id, reported_by_tool=reported_by_tool, error=error,
        )

    def mark_feedback_status(self, dispatch_id: str, *, delivered: bool, error: str = "",
                             callback_session_id: str = "") -> GroupTaskDispatch | None:
        return mark_dispatch_feedback_status(
            self.repo, dispatch_id, delivered=delivered, error=error, callback_session_id=callback_session_id,
        )

    def record_help_callback_session(self, dispatch_id: str, help_id: str,
                                     callback_session_id: str) -> GroupTaskDispatch | None:
        return record_help_callback_session(self.repo, dispatch_id, help_id, callback_session_id)

    def record_help_request(self, group_id: str, member_id: str, command: AskGroupLeader, *,
                            member_session_id: str = "", active_dispatch_id: str = ""):
        return record_help_request(
            self.repo, group_id, member_id, command,
            member_session_id=member_session_id, active_dispatch_id=active_dispatch_id,
        )

    def record_node_help_request(self, member_id: str, command: AskGroupLeader, *,
                                 member_session_id: str = "", active_dispatch_id: str = ""):
        return record_node_help_request(
            self.repo, member_id, command,
            member_session_id=member_session_id, active_dispatch_id=active_dispatch_id,
        )

    def resume_waiting_dispatch(self, group_id: str, leader_id: str, leader_session_id: str,
                                member_id: str, member_session_id: str, reply_prompt: str):
        return resume_waiting_dispatch(
            self.repo, group_id, leader_id, leader_session_id, member_id, member_session_id, reply_prompt,
        )

    def record_review_verdict(self, group_id: str, leader_id: str, dispatch_id: str,
                              verdict: ReviewVerdict) -> GroupTaskDispatch:
        from .review_contracts import record_dispatch_review_verdict
        return record_dispatch_review_verdict(self.repo, group_id, leader_id, dispatch_id, verdict)
