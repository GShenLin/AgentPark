"""Invoke each tool once; reporting deadlines never cancel its worker."""
from src.runtime_cancellation import CancellationRequested
from .tool_execution_result import build_error_result
from .tool_invocation import invoke_tool_function
from .tool_rw_lock import ToolRWLock, defer_current_rw_ticket_release, resolve_tool_concurrency_mode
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
    rw_lock: ToolRWLock | None = None,
    concurrency_mode: str | None = None,
):
    direct_ticket = None
    if rw_lock is not None:
        mode = concurrency_mode or resolve_tool_concurrency_mode(func, tool_name)
        direct_ticket = rw_lock.reserve(mode)
        try:
            rw_lock.acquire_ticket(direct_ticket, cancel_event=cancel_source)
        except CancellationRequested as exc:
            return build_error_result("stopped", tool_name=tool_name, error=str(exc))

    deferred_direct = False
    try:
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
        result = task.wait(timeout_seconds, cancel_source=cancel_source, initial=True)
        # If cancelled while in-flight and worker has not exited yet, keep holding the RW lock
        # until the underlying ToolTask actually completes so no later tool races against it.
        if result.status == "cancellation_failed" and not task.done.is_set():
            if direct_ticket is not None and rw_lock is not None:
                deferred_direct = True
                task.on_completed(lambda _final: rw_lock.release_ticket(direct_ticket))
            else:
                defer_current_rw_ticket_release(task.on_completed)
        return result
    finally:
        if direct_ticket is not None and rw_lock is not None and not deferred_direct:
            rw_lock.release_ticket(direct_ticket)
