from __future__ import annotations

import json
import ntpath
import os
import posixpath
import threading
from dataclasses import dataclass
from typing import Callable

from functions.apply_patch_tool import apply_patch
from functions.console_tools import execute_console_command
from functions.file_read_tools import read_file
from functions.image_tools import view_image
from functions.file_write_tools import write_file
from functions.rg_tools import rg_list_files, rg_search_text
from src.remote_workspace.capabilities import STANDALONE_REMOTE_CAPABILITIES
from src.runtime_cancellation import CancellationRequested
from src.runtime_cancellation import raise_if_cancel_requested

from .protocol import ProtocolError, RemoteTask
from .directories import list_directories
from src.workspace_directories import CreateDirectoryRequest, create_directory


@dataclass
class _WorkspaceAgent:
    config: dict[str, object]
    cancel_event: threading.Event


ToolOperation = Callable[..., str]


class WorkspaceOperationRegistry:
    """Executes the canonical AgentPark workspace functions for a remote task."""

    def __init__(self) -> None:
        self._operations: dict[str, ToolOperation] = {
            "apply_patch": apply_patch,
            "execute_console_command": execute_console_command,
            "read_file": read_file,
            "view_image": view_image,
            "rg_list_files": rg_list_files,
            "rg_search_text": rg_search_text,
            "write_file": write_file,
        }

    @property
    def capabilities(self) -> tuple[str, ...]:
        return tuple(sorted(STANDALONE_REMOTE_CAPABILITIES))

    def execute(
        self,
        task: RemoteTask,
        *,
        cancel_event: threading.Event | None = None,
    ) -> str:
        task_cancel_event = cancel_event or threading.Event()
        try:
            raise_if_cancel_requested(task_cancel_event)
            return self._execute(task, task_cancel_event)
        except CancellationRequested as exc:
            return json.dumps(
                {"status": "stopped", "error": str(exc)},
                ensure_ascii=False,
            )

    def _execute(self, task: RemoteTask, cancel_event: threading.Event) -> str:
        working_path = validate_working_path(task.working_path)
        if task.tool_name == "search_workspace_files":
            from pathlib import Path
            from src.workspace_file_index import workspace_file_indexes
            from src.workspace_file_search import FileSearchQuery
            return workspace_file_indexes.search(Path(working_path), FileSearchQuery.model_validate(task.arguments)).model_dump_json()
        if task.tool_name == "workspace_git":
            from src.workspace_git import execute_git_envelope
            return execute_git_envelope(working_path, task.arguments)
        if task.tool_name == "desktop_annotations":
            from src.desktop_annotations.execution import ExecutionAnnotationCommand, execution_annotations
            result = execution_annotations.execute(ExecutionAnnotationCommand.model_validate(task.arguments))
            return result.model_dump_json()
        if task.tool_name == "desktop_screen":
            from src.desktop_capture.contracts import CaptureRequest
            from src.desktop_capture.windows import execute_capture
            result = execute_capture(CaptureRequest.model_validate(task.arguments))
            raise_if_cancel_requested(cancel_event)
            return result.model_dump_json()
        if task.tool_name == "inspect_workspace":
            from .inspection import inspect_workspace
            if task.arguments:
                raise ProtocolError("inspect_workspace accepts no arguments")
            return inspect_workspace(working_path).model_dump_json()
        if task.tool_name == "list_directories":
            return list_directories(task.arguments, working_path)
        if task.tool_name == "create_directory":
            return create_directory(CreateDirectoryRequest.model_validate(task.arguments)).model_dump_json()
        operation = self._operations.get(task.tool_name)
        if operation is None:
            raise ProtocolError(f"unsupported standalone remote tool: {task.tool_name}")
        arguments = dict(task.arguments)
        if "agent" in arguments:
            raise ProtocolError("tool arguments must not contain the reserved agent field")
        if task.tool_name == "execute_console_command":
            arguments["timeout_seconds"] = task.timeout_seconds
        agent = _WorkspaceAgent(
            config={"working_path": working_path, "remote_enabled": False},
            cancel_event=cancel_event,
        )
        result = operation(agent=agent, **arguments)
        if not isinstance(result, str):
            raise ProtocolError(f"remote tool {task.tool_name} returned a non-string result")
        return result


def validate_working_path(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProtocolError("Remote WorkingPath must be a non-empty absolute path")
    path = os.path.normpath(value.strip())
    if not (ntpath.isabs(path) or posixpath.isabs(path)):
        raise ProtocolError(f"Remote WorkingPath must be an absolute path: {path}")
    if not os.path.isdir(path):
        raise ProtocolError(f"Remote WorkingPath directory does not exist: {path}")
    return path
