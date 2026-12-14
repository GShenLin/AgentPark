"""Shared Layer 0 tool response, progress ContextVar, and agent-send hook."""
from __future__ import annotations

import json
from contextvars import ContextVar
from importlib import import_module
from typing import Any, Callable


_CURRENT_TASK: ContextVar[Any] = ContextVar("agentpark_tool_task", default=None)
_AGENT_SENDER: Callable[..., Any] | None = None


def tool_json_payload(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def tool_json_error(message: object, **extra: Any) -> str:
    payload = {"status": "error", "error": str(message)}
    payload.update(extra)
    return tool_json_payload(payload)


def report_tool_progress(progress: dict[str, Any], *, request_report: bool = False) -> None:
    task = _CURRENT_TASK.get()
    if task is not None:
        with task.condition:
            task.progress = dict(progress)
            if request_report:
                task.report_requested = True
            task.condition.notify_all()


def current_tool_task():
    return _CURRENT_TASK.get()


def register_agent_sender(sender: Callable[..., Any]) -> None:
    global _AGENT_SENDER
    _AGENT_SENDER = sender


def send_registered_agent(agent: object, *, tools=None, run_tools=None):
    sender = _AGENT_SENDER
    if sender is None:
        agent_config = import_module("src.providers.agent_config")
        agent_invocation = import_module("src.providers.agent_invocation")
        return agent_invocation.send_agent(agent, agent_config.AgentSendContext(tools=tools, run_tools=run_tools))
    return sender(agent, tools=tools, run_tools=run_tools)


__all__ = [
    "_CURRENT_TASK",
    "current_tool_task",
    "register_agent_sender",
    "report_tool_progress",
    "send_registered_agent",
    "tool_json_error",
    "tool_json_payload",
]
