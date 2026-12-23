"""Invoke each tool once; reporting deadlines never cancel its worker."""
from .tool_execution_result import build_error_result
from .tool_invocation import invoke_tool_function
from .tool_tasks import task_registry_for


def execute_local_tool_function(
    *,
    func,
    args,
    agent,
    tool_name,
    timeout_seconds,
    cancel_source,
    exclusive_key=None,
):
    registry = task_registry_for(agent)
    task, existing, existing_summary = registry.start_or_existing(
        tool_name=tool_name,
        agent=agent,
        cancel_source=cancel_source,
        operation=lambda: invoke_tool_function(func, args, agent=agent),
        exclusive_key=exclusive_key,
    )
    if existing is not None:
        return build_error_result(
            "blocked",
            tool_name=tool_name,
            error=(
                f"{tool_name} is already running in this Agent run (task_id={existing.task_id}); "
                "did not start a second task or cancel the existing task."
            ),
            result={
                "reason": "already_running",
                "restarted": False,
                "duplicate_blocked": True,
                "exclusive_key": exclusive_key,
                "existing_task_id": existing.task_id,
                "existing_task": existing_summary,
                "continuation": {
                    "tool": "wait_tool_task",
                    "arguments": {"task_id": existing.task_id, "wait_seconds": 30},
                    "instruction": (
                        "An exclusive task is already running. Do not start a second instance. "
                        "Use wait_tool_task, read_tool_task, or stop_tool_task on existing_task_id."
                    ),
                },
            },
        )
    return task.wait(timeout_seconds, cancel_source=cancel_source, initial=True)
