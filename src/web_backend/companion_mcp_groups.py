"""Companion MCP facade for group leader/member tools (listGroup, dispatchGroupTask, listGroupTasks, askGroupLeader, reportGroupTaskResult)."""
from __future__ import annotations

from typing import Any

from src.agent_groups.contracts import GroupError
from src.agent_groups.delegation import AskGroupLeader, DispatchGroupTask, ListGroupTasks, ReportGroupTaskResult
from .companion_mcp_errors import CompanionError


class CompanionMcpGroupTools:
    def __init__(self, core: Any) -> None:
        self.core = core

    def _require_caller(self, caller: dict[str, str] | None) -> tuple[str, str, str, str]:
        info = caller if isinstance(caller, dict) else {}
        graph_id = str(info.get("graph_id") or "default").strip() or "default"
        node_id = str(info.get("node_id") or "").strip()
        session_id = str(info.get("session_id") or "default").strip() or "default"
        dispatch_id = str(info.get("dispatch_id") or "").strip()
        if not node_id:
            raise ValueError("group tools require calling node identity headers (x-agentpark-node-id)")
        return graph_id, node_id, session_id, dispatch_id

    @staticmethod
    def _run(callback) -> dict[str, Any]:
        try:
            return callback()
        except GroupError as exc:
            return CompanionError("group_error", str(exc)).to_result()

    def list_group(self, *, caller: dict[str, str] | None = None) -> dict[str, Any]:
        graph_id, node_id, session_id, dispatch_id = self._require_caller(caller)
        return self._run(
            lambda: self.core.group_tasks.list_group(
                graph_id, node_id, session_id=session_id, active_dispatch_id=dispatch_id,
            )
        )

    def dispatch_group_task(
        self,
        *,
        member_id: str,
        title: str,
        prompt: str,
        member_session_id: str | None = None,
        caller: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        graph_id, node_id, session_id, dispatch_id = self._require_caller(caller)
        command = DispatchGroupTask.model_validate({
            "member_id": member_id,
            "title": title,
            "prompt": prompt,
            "member_session_id": member_session_id or None,
        })
        return self._run(
            lambda: self.core.group_tasks.dispatch_task(
                graph_id,
                node_id,
                session_id,
                command,
                active_dispatch_id=dispatch_id,
            )
        )

    def list_group_tasks(
        self,
        *,
        task_id: str | None = None,
        member_id: str | None = None,
        status: str | None = None,
        limit: int = 20,
        caller: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        graph_id, node_id, _, _ = self._require_caller(caller)
        command = ListGroupTasks.model_validate({
            "task_id": task_id or None,
            "member_id": member_id or None,
            "status": status or None,
            "limit": limit,
        })
        return self._run(lambda: self.core.group_tasks.list_tasks(graph_id, node_id, command))

    def report_group_task_result(
        self,
        *,
        summary: str,
        task_id: str | None = None,
        status: str = "completed",
        artifacts: list[str] | None = None,
        caller: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        graph_id, node_id, session_id, dispatch_id = self._require_caller(caller)
        command = ReportGroupTaskResult.model_validate({
            "task_id": task_id or None,
            "status": status,
            "summary": summary,
            "artifacts": list(artifacts or []),
        })
        return self._run(
            lambda: self.core.group_tasks.report_result(
                graph_id,
                node_id,
                command,
                member_session_id=session_id,
                active_dispatch_id=dispatch_id,
                reported_by_tool=True,
            )
        )

    def ask_group_leader(
        self,
        *,
        message: str,
        task_id: str | None = None,
        leader_id: str | None = None,
        pause_for_reply: bool = True,
        artifacts: list[str] | None = None,
        caller: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        graph_id, node_id, session_id, dispatch_id = self._require_caller(caller)
        command = AskGroupLeader.model_validate({
            "message": message,
            "task_id": task_id or None,
            "leader_id": leader_id or None,
            "pause_for_reply": pause_for_reply,
            "artifacts": list(artifacts or []),
        })
        return self._run(
            lambda: self.core.group_tasks.ask_leader(
                graph_id,
                node_id,
                command,
                member_session_id=session_id,
                active_dispatch_id=dispatch_id,
            )
        )


__all__ = ["CompanionMcpGroupTools"]
