"""Dual-state lifecycle tracker and structured activity events for in-node subagents."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import logging
import threading
import time
from typing import Any, Literal

from src.tool.tool_event_protocol import ToolEventCallback, emit_tool_event, runtime_event_timestamps

logger = logging.getLogger(__name__)

ToolStatus = Literal["pending", "running", "completed", "failed"]
AgentStatus = Literal["queued", "running", "completed", "failed", "cancelled"]

TOOL_STATUSES: frozenset[str] = frozenset({"pending", "running", "completed", "failed"})
AGENT_STATUSES: frozenset[str] = frozenset({"queued", "running", "completed", "failed", "cancelled"})
_TERMINAL_AGENT_STATUSES = frozenset({"completed", "failed", "cancelled"})
_TERMINAL_TOOL_STATUSES = frozenset({"completed", "failed"})

_BIND_LOCK = threading.Lock()
_CURRENT_TOOL_CALL_ID: ContextVar[str] = ContextVar("agentpark_current_tool_call_id", default="")


def current_tool_call_id() -> str:
    return _CURRENT_TOOL_CALL_ID.get()


@contextmanager
def tool_call_id_scope(call_id: str | None):
    token = _CURRENT_TOOL_CALL_ID.set(str(call_id or "").strip())
    try:
        yield
    finally:
        _CURRENT_TOOL_CALL_ID.reset(token)


@dataclass(frozen=True)
class SubagentRecord:
    """Immutable dual-state snapshot of a tracked subagent."""

    subagent_id: str
    role: str
    role_name: str
    mode: str
    parent_tool_call_id: str
    tool_status: ToolStatus
    agent_status: AgentStatus
    started_at: float | None = None
    finished_at: float | None = None
    tool_calls_count: int = 0
    summary: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "subagent_id": self.subagent_id,
            "role": self.role,
            "role_name": self.role_name,
            "mode": self.mode,
            "parent_tool_call_id": self.parent_tool_call_id,
            "tool_status": self.tool_status,
            "agent_status": self.agent_status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "tool_calls_count": self.tool_calls_count,
            "summary": self.summary,
            "error": self.error,
        }


@dataclass(frozen=True)
class SubagentActivityEvent:
    """Structured incremental activity event emitted on meaningful dual-state transitions."""

    subagent_id: str
    role: str
    role_name: str
    mode: str
    parent_tool_call_id: str
    tool_status: ToolStatus
    agent_status: AgentStatus
    started_at: float | None = None
    finished_at: float | None = None
    tool_calls_count: int = 0
    summary: str = ""
    error: str = ""
    changed_fields: tuple[str, ...] = ()
    event_type: Literal["subagent_activity"] = "subagent_activity"

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "type": self.event_type,
            "subagent_id": self.subagent_id,
            "role": self.role,
            "role_name": self.role_name,
            "mode": self.mode,
            "parent_tool_call_id": self.parent_tool_call_id,
            "tool_status": self.tool_status,
            "agent_status": self.agent_status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "tool_calls_count": self.tool_calls_count,
            "summary": self.summary,
            "error": self.error,
            "changed_fields": list(self.changed_fields),
        }
        payload.update(runtime_event_timestamps())
        return payload


def _signature(record: SubagentRecord) -> tuple[Any, ...]:
    return (
        record.role,
        record.role_name,
        record.mode,
        record.parent_tool_call_id,
        record.tool_status,
        record.agent_status,
        record.tool_calls_count,
        record.summary,
        record.error,
    )


def _changed_field_names(previous: SubagentRecord | None, current: SubagentRecord) -> tuple[str, ...]:
    if previous is None:
        return ("subagent_id", "tool_status", "agent_status")
    tracked_fields = (
        "role",
        "role_name",
        "mode",
        "parent_tool_call_id",
        "tool_status",
        "agent_status",
        "tool_calls_count",
        "summary",
        "error",
    )
    return tuple(f for f in tracked_fields if getattr(previous, f) != getattr(current, f))


class SubagentTracker:
    """Thread-safe dual-state (tool_status x agent_status) tracker with observation deduplication."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: dict[str, SubagentRecord] = {}
        self._signatures: dict[str, tuple[Any, ...]] = {}

    def observe(
        self,
        subagent_id: str,
        *,
        role: str | None = None,
        role_name: str | None = None,
        mode: str | None = None,
        parent_tool_call_id: str | None = None,
        tool_status: ToolStatus | None = None,
        agent_status: AgentStatus | None = None,
        started_at: float | None = None,
        finished_at: float | None = None,
        tool_calls_count: int | None = None,
        summary: str | None = None,
        error: str | None = None,
    ) -> SubagentActivityEvent | None:
        sid = str(subagent_id or "").strip()
        if not sid:
            raise ValueError("subagent_id must be a non-empty string.")
        if tool_status is not None and tool_status not in TOOL_STATUSES:
            raise ValueError(f"Invalid tool_status {tool_status!r}; expected one of {sorted(TOOL_STATUSES)}.")
        if agent_status is not None and agent_status not in AGENT_STATUSES:
            raise ValueError(f"Invalid agent_status {agent_status!r}; expected one of {sorted(AGENT_STATUSES)}.")
        if tool_calls_count is not None and (isinstance(tool_calls_count, bool) or tool_calls_count < 0):
            raise ValueError("tool_calls_count must be a non-negative integer.")

        with self._lock:
            return self._observe_locked(
                sid,
                role=role,
                role_name=role_name,
                mode=mode,
                parent_tool_call_id=parent_tool_call_id,
                tool_status=tool_status,
                agent_status=agent_status,
                started_at=started_at,
                finished_at=finished_at,
                tool_calls_count=tool_calls_count,
                summary=summary,
                error=error,
            )

    def _observe_locked(
        self,
        sid: str,
        *,
        role: str | None = None,
        role_name: str | None = None,
        mode: str | None = None,
        parent_tool_call_id: str | None = None,
        tool_status: ToolStatus | None = None,
        agent_status: AgentStatus | None = None,
        started_at: float | None = None,
        finished_at: float | None = None,
        tool_calls_count: int | None = None,
        summary: str | None = None,
        error: str | None = None,
    ) -> SubagentActivityEvent | None:
        prev = self._records.get(sid)
        if prev is not None and prev.agent_status in _TERMINAL_AGENT_STATUSES:
            if agent_status is None or agent_status not in _TERMINAL_AGENT_STATUSES:
                return None
        resolved_tool_status: ToolStatus = (
            tool_status if tool_status is not None else (prev.tool_status if prev is not None else "pending")
        )
        resolved_agent_status: AgentStatus = (
            agent_status if agent_status is not None else (prev.agent_status if prev is not None else "queued")
        )
        now = time.time()
        resolved_started = started_at if started_at is not None else (prev.started_at if prev is not None else None)
        if resolved_started is None and (resolved_tool_status == "running" or resolved_agent_status == "running"):
            resolved_started = now
        resolved_finished = finished_at if finished_at is not None else (prev.finished_at if prev is not None else None)
        if resolved_finished is None and (
            resolved_agent_status in _TERMINAL_AGENT_STATUSES
            or resolved_tool_status in _TERMINAL_TOOL_STATUSES
        ):
            resolved_finished = now

        record = SubagentRecord(
            subagent_id=sid,
            role=role if role is not None else (prev.role if prev is not None else ""),
            role_name=role_name if role_name is not None else (prev.role_name if prev is not None else ""),
            mode=mode if mode is not None else (prev.mode if prev is not None else "research"),
            parent_tool_call_id=(
                parent_tool_call_id
                if parent_tool_call_id is not None
                else (prev.parent_tool_call_id if prev is not None else "")
            ),
            tool_status=resolved_tool_status,
            agent_status=resolved_agent_status,
            started_at=resolved_started,
            finished_at=resolved_finished,
            tool_calls_count=(
                int(tool_calls_count)
                if tool_calls_count is not None
                else (prev.tool_calls_count if prev is not None else 0)
            ),
            summary=summary if summary is not None else (prev.summary if prev is not None else ""),
            error=error if error is not None else (prev.error if prev is not None else ""),
        )
        sig = _signature(record)
        if self._signatures.get(sid) == sig:
            return None
        changed = _changed_field_names(prev, record)
        self._records[sid] = record
        self._signatures[sid] = sig
        return SubagentActivityEvent(
            subagent_id=record.subagent_id,
            role=record.role,
            role_name=record.role_name,
            mode=record.mode,
            parent_tool_call_id=record.parent_tool_call_id,
            tool_status=record.tool_status,
            agent_status=record.agent_status,
            started_at=record.started_at,
            finished_at=record.finished_at,
            tool_calls_count=record.tool_calls_count,
            summary=record.summary,
            error=record.error,
            changed_fields=changed,
        )

    def increment_tool_calls(self, subagent_id: str, delta: int = 1) -> SubagentActivityEvent | None:
        if isinstance(delta, bool) or delta <= 0:
            raise ValueError("delta must be a positive integer.")
        sid = str(subagent_id or "").strip()
        if not sid:
            raise ValueError("subagent_id must be a non-empty string.")
        with self._lock:
            prev = self._records.get(sid)
            next_count = (prev.tool_calls_count if prev is not None else 0) + delta
            return self._observe_locked(sid, tool_calls_count=next_count)

    def get(self, subagent_id: str) -> SubagentRecord | None:
        with self._lock:
            return self._records.get(subagent_id)

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [record.to_dict() for record in self._records.values()]

    @staticmethod
    def emit_to(callback: ToolEventCallback | None, event: SubagentActivityEvent | None) -> None:
        if event is None or not callable(callback):
            return
        try:
            emit_tool_event(callback, event.to_payload())
        except Exception:
            logger.warning("Failed to emit subagent_activity event for %s", event.subagent_id, exc_info=True)


def subagent_tracker_for(parent_agent: object) -> SubagentTracker:
    """Return the per-agent SubagentTracker, lazily creating one when absent."""
    if parent_agent is None:
        return SubagentTracker()
    with _BIND_LOCK:
        existing = getattr(parent_agent, "_subagent_tracker", None)
        if isinstance(existing, SubagentTracker):
            return existing
        tracker = SubagentTracker()
        setattr(parent_agent, "_subagent_tracker", tracker)
        return tracker


__all__ = [
    "AGENT_STATUSES",
    "AgentStatus",
    "SubagentActivityEvent",
    "SubagentRecord",
    "SubagentTracker",
    "TOOL_STATUSES",
    "ToolStatus",
    "current_tool_call_id",
    "subagent_tracker_for",
    "tool_call_id_scope",
]
