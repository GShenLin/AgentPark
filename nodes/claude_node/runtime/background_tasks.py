"""Track native Claude task lifecycle events, including terminal update patches."""
from __future__ import annotations

import json

from claude_agent_sdk import SystemMessage


class ClaudeBackgroundTasks:
    def __init__(self):
        self.active: set[str] = set()

    def handle(self, message: object, *, interrupted: bool = False) -> None:
        if not isinstance(message, SystemMessage) or message.subtype not in {
                "task_started", "task_updated", "task_notification", "task_progress"}:
            return
        data = message.data
        task_id = data.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("Claude task lifecycle requires a task_id.")
        if message.subtype == "task_started":
            self.active.add(task_id)
        elif message.subtype in {"task_notification", "task_updated"}:
            patch = data if message.subtype == "task_notification" else data.get("patch")
            if not isinstance(patch, dict):
                raise ValueError("Claude task_updated requires a patch object.")
            status = patch.get("status")
            if status in {"completed", "failed", "stopped", "killed"}:
                self.active.discard(task_id)
                if status != "completed" and not (interrupted and status in {"stopped", "killed"}):
                    raise RuntimeError("Claude background task did not complete: " + json.dumps(data, ensure_ascii=False))
            elif status in {"pending", "running", "paused"}:
                self.active.add(task_id)
