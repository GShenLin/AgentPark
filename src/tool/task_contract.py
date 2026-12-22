"""Unified async task identity and status contract shared across local, remote, and MCP tasks."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

VALID_TASK_BACKENDS = frozenset({"local_thread", "remote_workspace", "mcp_task"})
VALID_TASK_STATUSES = frozenset({
    "running",
    "input_required",
    "completed",
    "failed",
    "cancelled",
    "unknown_unverified",
})


@dataclass(frozen=True)
class UnifiedTaskMetadata:
    internal_task_id: str
    tool_name: str
    backend: str
    status: str
    state_version: int = 1
    external_task_id: str = ""
    call_id: str = ""
    owner_node_id: str = ""
    owner_session_id: str = ""
    recoverable_across_restart: bool = False
    input_request: dict[str, Any] | None = None
    cancel_reason: str = ""
    timeout_reason: str = ""
    result_ref: str = ""

    def __post_init__(self) -> None:
        if not str(self.internal_task_id or "").strip():
            raise ValueError("internal_task_id must be a non-empty string.")
        if self.backend not in VALID_TASK_BACKENDS:
            raise ValueError(f"Unsupported task backend: {self.backend!r}")
        if self.status not in VALID_TASK_STATUSES:
            raise ValueError(f"Unsupported task status: {self.status!r}")
        if self.backend == "local_thread" and self.recoverable_across_restart:
            raise ValueError("In-process local_thread tasks cannot claim recoverable_across_restart=True.")
        if not isinstance(self.state_version, int) or isinstance(self.state_version, bool) or self.state_version < 1:
            raise ValueError("state_version must be a positive integer.")

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        return {k: v for k, v in payload.items() if v not in ("", None)}


def build_local_task_metadata(
    *,
    task_id: str,
    tool_name: str,
    status: str = "running",
    state_version: int = 1,
    owner_node_id: str = "",
    owner_session_id: str = "",
    cancel_reason: str = "",
) -> UnifiedTaskMetadata:
    return UnifiedTaskMetadata(
        internal_task_id=task_id,
        tool_name=tool_name,
        backend="local_thread",
        status=status,
        state_version=state_version,
        owner_node_id=owner_node_id,
        owner_session_id=owner_session_id,
        recoverable_across_restart=False,
        cancel_reason=cancel_reason,
    )


def build_external_task_metadata(
    *,
    internal_task_id: str,
    external_task_id: str,
    tool_name: str,
    backend: str,
    status: str = "running",
    state_version: int = 1,
    call_id: str = "",
    owner_node_id: str = "",
    owner_session_id: str = "",
    recoverable_across_restart: bool = False,
    input_request: dict[str, Any] | None = None,
    cancel_reason: str = "",
    timeout_reason: str = "",
    result_ref: str = "",
) -> UnifiedTaskMetadata:
    if backend not in {"remote_workspace", "mcp_task"}:
        raise ValueError(f"External task backend must be remote_workspace or mcp_task, got {backend!r}")
    if not str(external_task_id or "").strip():
        raise ValueError("external_task_id is required for external tasks.")
    return UnifiedTaskMetadata(
        internal_task_id=internal_task_id,
        external_task_id=external_task_id,
        call_id=call_id,
        tool_name=tool_name,
        backend=backend,
        status=status,
        state_version=state_version,
        owner_node_id=owner_node_id,
        owner_session_id=owner_session_id,
        recoverable_across_restart=bool(recoverable_across_restart),
        input_request=dict(input_request) if isinstance(input_request, dict) else None,
        cancel_reason=cancel_reason,
        timeout_reason=timeout_reason,
        result_ref=result_ref,
    )


__all__ = [
    "UnifiedTaskMetadata",
    "VALID_TASK_BACKENDS",
    "VALID_TASK_STATUSES",
    "build_external_task_metadata",
    "build_local_task_metadata",
]
