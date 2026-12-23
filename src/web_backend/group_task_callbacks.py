"""Fresh-session leader callback delivery for member help requests and task reports."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from src.agent_groups.contracts import GroupHelpRequest, GroupTaskDispatch
from src.agent_groups.delegation import GroupDelegation
from src.agent_groups.repository import GroupRepository
from src.node_storage.node_session_store import DEFAULT_SESSION_ID
from .group_task_context import build_leader_callback_context
from .group_task_messages import build_feedback_queue_item, build_help_queue_item, read_node_display_name

logger = logging.getLogger(__name__)


def deliver_help_to_leader_session(
    core: Any,
    *,
    graph_id: str,
    graph_dir: Path,
    repo: GroupRepository,
    group_id: str,
    leader_id: str,
    member_id: str,
    member_session_id: str,
    help_request: GroupHelpRequest,
    dispatch: GroupTaskDispatch | None,
) -> tuple[bool, str]:
    """Deliver a member help request into a brand-new leader session with full task context."""
    member_name = read_node_display_name(graph_dir, member_id)
    context = build_leader_callback_context(graph_dir, repo, dispatch, exclude_help_id=help_request.id)
    item = build_help_queue_item(
        group_id=group_id,
        member_name=member_name,
        member_id=member_id,
        member_session_id=member_session_id,
        help_request=help_request,
        dispatch=dispatch,
        context=context,
    )
    title = f"组求助：{dispatch.title}" if dispatch is not None else f"组求助：{member_name}"
    try:
        enqueued = core.node_ops.enqueue_session_task(
            leader_id,
            item,
            graph_id=graph_id,
            title=title[:120],
        )
    except Exception:
        logger.exception(
            "Failed to deliver group help request to fresh leader session: graph=%s leader=%s help=%s",
            graph_id, leader_id, help_request.id,
        )
        return False, ""
    callback_session_id = str((enqueued or {}).get("session_id") or DEFAULT_SESSION_ID)
    return True, callback_session_id


def deliver_feedback_to_leader_session(
    core: Any,
    *,
    graph_id: str,
    graph_dir: Path,
    repo: GroupRepository,
    delegation: GroupDelegation,
    dispatch: GroupTaskDispatch,
    report_key: str = "",
) -> tuple[str, GroupTaskDispatch]:
    """Deliver a member task report into a brand-new leader session with full task context."""
    member_name = read_node_display_name(graph_dir, dispatch.member_node_id)
    context = build_leader_callback_context(graph_dir, repo, dispatch, exclude_latest_report=True)
    item = build_feedback_queue_item(dispatch, member_name=member_name, report_key=report_key, context=context)
    prefix = "组异常" if dispatch.status == "failed" else "组汇报"
    title = f"{prefix}：{dispatch.title}"[:120]
    try:
        enqueued = core.node_ops.enqueue_session_task(
            dispatch.leader_node_id,
            item,
            graph_id=graph_id,
            title=title,
        )
    except Exception as exc:
        logger.exception(
            "Failed to deliver group task feedback to fresh leader session: graph=%s leader=%s dispatch=%s",
            graph_id, dispatch.leader_node_id, dispatch.id,
        )
        updated = delegation.mark_feedback_status(
            dispatch.id, delivered=False, error=f"{type(exc).__name__}: {exc}",
        )
        return "", updated or dispatch
    callback_session_id = str((enqueued or {}).get("session_id") or DEFAULT_SESSION_ID)
    updated = delegation.mark_feedback_status(
        dispatch.id, delivered=True, callback_session_id=callback_session_id,
    )
    return callback_session_id, updated or dispatch
