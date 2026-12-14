"""Derive actionable recipients from task transitions, never from prose."""
from .contracts import AgentGroup, GroupTask
from .settings import read_group_settings


def ready(group: AgentGroup, task: GroupTask) -> bool:
    states = {item.id: item.status for item in group.tasks}
    return bool(task.owner_id and task.status != "done"
                and all(states[dependency] == "done" for dependency in task.dependencies))


def task_actions(group: AgentGroup, task: GroupTask, previous: GroupTask | None = None,
                 *, actor_id: str | None = None) -> dict[str, list[str]]:
    actions = {}
    # Assignment or changed requirements need the owner. Routine evidence/status
    # edits remain visible on the board without waking unrelated specialists.
    if read_group_settings().task_notifications.assignment and task.owner_id != actor_id and ready(group, task) and (
        previous is None or previous.owner_id != task.owner_id
        or previous.title != task.title
        or previous.description != task.description
        or previous.dependencies != task.dependencies
        or (previous.status != task.status and task.status in ("todo", "in_progress"))
    ):
        actions.setdefault(task.owner_id, []).append(task.id)
    return actions


def newly_ready_dependents(group: AgentGroup, task: GroupTask, previous: GroupTask) -> list[GroupTask]:
    if (not read_group_settings().task_notifications.dependency_ready
            or task.status != "done" or previous.status == "done"):
        return []
    return [dependent for dependent in group.tasks if task.id in dependent.dependencies and ready(group, dependent)]
