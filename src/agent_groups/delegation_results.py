"""Member task result recording across single or multiple superior groups."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from .contracts import (
    Contract,
    DiffRange,
    GroupConflict,
    GroupNotFound,
    GroupPermissionError,
    GroupTaskDispatch,
    GroupTaskReportRecord,
    Identifier,
    ReviewVerdict,
    Text,
)
from .repository import GroupRepository, timestamp


class ReportGroupTaskResult(Contract):
    task_id: Identifier | None = None
    status: Literal["completed", "failed"] = "completed"
    summary: Text
    artifacts: list[str] = Field(default_factory=list, max_length=50)
    diff_range: DiffRange | None = None
    review_verdict: ReviewVerdict | None = None


def _record_result_in_tx(
    repo: GroupRepository,
    db,
    groups_by_id: dict[str, Any],
    member_id: str,
    command: ReportGroupTaskResult,
    *,
    member_session_id: str = "",
    active_dispatch_id: str = "",
    reported_by_tool: bool = True,
    error: str = "",
) -> tuple[GroupTaskDispatch, bool]:
    group_ids = list(groups_by_id.keys())
    placeholders = ",".join("?" for _ in group_ids)
    target_id = command.task_id or active_dispatch_id or None
    if target_id:
        dispatch = repo.read_dispatch(db, target_id)
        if dispatch.group_id not in groups_by_id:
            raise GroupNotFound("group task dispatch not found")
    else:
        rows = db.execute(
            f"""SELECT document FROM group_dispatches
                WHERE group_id IN ({placeholders}) AND member_node_id=? AND status IN ('running','queued')
                ORDER BY created_at DESC""",
            (*group_ids, member_id),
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
                    f"""SELECT document FROM group_dispatches
                        WHERE group_id IN ({placeholders}) AND member_node_id=? AND member_session_id=?
                        ORDER BY created_at DESC LIMIT 1""",
                    (*group_ids, member_id, member_session_id),
                ).fetchone()
            if fallback_row is None:
                fallback_row = db.execute(
                    f"""SELECT document FROM group_dispatches
                        WHERE group_id IN ({placeholders}) AND member_node_id=?
                        ORDER BY created_at DESC LIMIT 1""",
                    (*group_ids, member_id),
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
    group = groups_by_id[dispatch.group_id]
    now = timestamp()
    dispatch.status = command.status
    dispatch.waiting_for_leader = False
    dispatch.result_summary = command.summary
    dispatch.artifacts = [item.strip() for item in command.artifacts if isinstance(item, str) and item.strip()]
    if command.diff_range is not None:
        dispatch.diff_range = command.diff_range
    if command.review_verdict is not None:
        dispatch.review_verdict = command.review_verdict
    dispatch.report_history = [
        *dispatch.report_history[-49:],
        GroupTaskReportRecord(
            status=command.status,
            summary=command.summary,
            artifacts=list(dispatch.artifacts),
            reported_by_tool=reported_by_tool,
            created_at=now,
        ),
    ]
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
    repo.save_dispatch(db, dispatch)
    should_deliver = True if reported_by_tool else not dispatch.feedback_delivered
    repo.event(
        db,
        group,
        "group_task_reported",
        member_id,
        {
            "dispatch_id": dispatch.id,
            "status": dispatch.status,
            "title": dispatch.title,
            "leader_node_id": dispatch.leader_node_id,
            "leader_session_id": dispatch.leader_session_id,
        },
        recipients=[],
    )
    return dispatch, should_deliver


def record_group_result(
    repo: GroupRepository,
    group_id: str,
    member_id: str,
    command: ReportGroupTaskResult,
    *,
    member_session_id: str = "",
    active_dispatch_id: str = "",
    reported_by_tool: bool = True,
    error: str = "",
) -> tuple[GroupTaskDispatch, bool]:
    """Record a task result for a specific group; returns (dispatch, should_deliver_feedback)."""
    with repo.transaction() as db:
        group = repo.read(db, group_id, member_id)
        return _record_result_in_tx(
            repo,
            db,
            {group.id: group},
            member_id,
            command,
            member_session_id=member_session_id,
            active_dispatch_id=active_dispatch_id,
            reported_by_tool=reported_by_tool,
            error=error,
        )


def record_node_task_result(
    repo: GroupRepository,
    member_id: str,
    command: ReportGroupTaskResult,
    *,
    member_session_id: str = "",
    active_dispatch_id: str = "",
    reported_by_tool: bool = True,
    error: str = "",
) -> tuple[GroupTaskDispatch, bool]:
    """Record a task result across all groups where member_id is a subordinate member."""
    with repo.transaction() as db:
        rows = db.execute(
            """SELECT m.group_id, m.role
               FROM members m
               JOIN groups g ON g.id = m.group_id
               WHERE m.node_id = ?
               ORDER BY g.rowid""",
            (member_id,),
        ).fetchall()
        if not rows:
            raise GroupNotFound("current node does not belong to any collaboration group")
        parent_groups = {}
        for row in rows:
            if row["role"] == "member":
                grp = repo.read(db, row["group_id"], member_id)
                parent_groups[grp.id] = grp
        if not parent_groups:
            raise GroupPermissionError("only a group member with a superior leader can report task results")
        return _record_result_in_tx(
            repo,
            db,
            parent_groups,
            member_id,
            command,
            member_session_id=member_session_id,
            active_dispatch_id=active_dispatch_id,
            reported_by_tool=reported_by_tool,
            error=error,
        )


def mark_dispatch_feedback_status(
    repo: GroupRepository,
    dispatch_id: str,
    *,
    delivered: bool,
    error: str = "",
    callback_session_id: str = "",
) -> GroupTaskDispatch | None:
    """Update feedback delivery status and bind the latest fresh leader callback session."""
    clean_session = str(callback_session_id or "").strip()[:160]
    with repo.transaction() as db:
        try:
            dispatch = repo.read_dispatch(db, dispatch_id)
        except GroupNotFound:
            return None
        dispatch.feedback_delivered = delivered
        dispatch.feedback_error = error[:8000] if error else ""
        if clean_session:
            dispatch.last_callback_session_id = clean_session
            if dispatch.report_history:
                dispatch.report_history[-1].callback_session_id = clean_session
        dispatch.updated_at = timestamp()
        return repo.save_dispatch(db, dispatch)
