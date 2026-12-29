from __future__ import annotations

import asyncio
import inspect
import json
import ntpath
import os
import posixpath
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from functions.apply_patch_tool import apply_patch
from functions.console_tools import execute_console_command
from functions.file_read_tools import read_file
from functions.image_tools import view_image
from functions.file_write_tools import write_file
from functions.rg_tools import rg_list_files, rg_search_text
from src.remote_workspace.capabilities import STANDALONE_REMOTE_CAPABILITIES
from src.runtime_cancellation import CancellationRequested
from src.runtime_cancellation import raise_if_cancel_requested

from .binary_transfer import (
    BinaryFileStreamSender,
    CheckedFileMetadata,
    CheckedTransferRegistry,
    DEFAULT_CHUNK_BYTES,
    DEFAULT_MAX_FILE_BYTES,
    DEFAULT_WINDOW_CHUNKS,
    TransferSummary,
    open_checked_file_download,
    prepare_checked_file_download,
)
from .directories import list_directories
from .no_follow import resolve_confined_path
from .protocol import (
    CAPABILITY_CHECKED_BINARY_FILE_READ,
    PROTOCOL_CAPABILITIES,
    ProtocolError,
    RemoteTask,
    require_non_empty_string,
)
from src.workspace_directories import CreateDirectoryRequest, create_directory


@dataclass
class _WorkspaceAgent:
    config: dict[str, object]
    cancel_event: threading.Event


ToolOperation = Callable[..., str]
_BINARY_READ_OPERATION_NAMES = frozenset(
    {
        CAPABILITY_CHECKED_BINARY_FILE_READ,
        "checked_read_binary_file",
        "download_file_stream",
    }
)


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
        self._transfer_registry = CheckedTransferRegistry()

    @property
    def capabilities(self) -> tuple[str, ...]:
        return tuple(sorted(STANDALONE_REMOTE_CAPABILITIES))

    @property
    def protocol_capabilities(self) -> tuple[str, ...]:
        return tuple(sorted(PROTOCOL_CAPABILITIES))

    @property
    def advertised_capabilities(self) -> tuple[str, ...]:
        return tuple(sorted(STANDALONE_REMOTE_CAPABILITIES | PROTOCOL_CAPABILITIES))

    def prepare_checked_file_download(
        self,
        working_path: str,
        path: str,
        *,
        follow_symlinks: bool = False,
        max_bytes: int = DEFAULT_MAX_FILE_BYTES,
        transfer_id: str | None = None,
        preview_bytes: int = 0,
        hold_handle: bool = True,
    ) -> CheckedFileMetadata:
        root = validate_working_path(working_path)
        return prepare_checked_file_download(
            root,
            path,
            follow_symlinks=follow_symlinks,
            max_bytes=max_bytes,
            transfer_id=transfer_id,
            preview_bytes=preview_bytes,
            session_registry=self._transfer_registry if hold_handle else None,
        )

    def authorize_and_stream_file(
        self,
        transfer_id: str,
        send_frame: Callable[[bytes], Awaitable[None] | None],
        *,
        chunk_bytes: int = DEFAULT_CHUNK_BYTES,
        window_chunks: int = DEFAULT_WINDOW_CHUNKS,
    ) -> BinaryFileStreamSender:
        handle = self._transfer_registry.consume(transfer_id)
        return BinaryFileStreamSender(
            handle.metadata,
            handle.stream,
            send_frame,
            chunk_bytes=chunk_bytes,
            window_chunks=window_chunks,
            close_stream=True,
        )

    def reject_checked_file_download(self, transfer_id: str) -> bool:
        return self._transfer_registry.reject(transfer_id)

    def close_pending_transfers(self) -> None:
        self._transfer_registry.close_all()

    async def download_file_stream(
        self,
        working_path: str,
        path: str,
        send_frame: Callable[[bytes], Awaitable[None] | None],
        *,
        authorize: Callable[[CheckedFileMetadata], Awaitable[bool] | bool] | None = None,
        follow_symlinks: bool = False,
        max_bytes: int = DEFAULT_MAX_FILE_BYTES,
        chunk_bytes: int = DEFAULT_CHUNK_BYTES,
        window_chunks: int = DEFAULT_WINDOW_CHUNKS,
        cancel_event: asyncio.Event | None = None,
        ack_timeout: float = 30.0,
    ) -> tuple[CheckedFileMetadata, TransferSummary]:
        root = validate_working_path(working_path)
        handle = open_checked_file_download(
            root,
            path,
            follow_symlinks=follow_symlinks,
            max_bytes=max_bytes,
        )
        try:
            if authorize is not None:
                decision = authorize(handle.metadata)
                allowed = await decision if inspect.isawaitable(decision) else bool(decision)
                if not allowed:
                    raise PermissionError(f"Binary file download rejected for {handle.metadata.relative_path}")
            sender = BinaryFileStreamSender(
                handle.metadata,
                handle.stream,
                send_frame,
                chunk_bytes=chunk_bytes,
                window_chunks=window_chunks,
                close_stream=True,
            )
        except BaseException:
            handle.close()
            raise
        summary = await sender.send_all(cancel_event=cancel_event, ack_timeout=ack_timeout)
        return handle.metadata, summary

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
        if task.tool_name in _BINARY_READ_OPERATION_NAMES:
            return self._execute_checked_binary_file_operation(working_path, task.arguments)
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
        if task.tool_name in {"read_file", "write_file"}:
            arguments = self._confine_file_argument(working_path, arguments, "file_path")
        elif task.tool_name in {"view_image", "rg_list_files", "rg_search_text"}:
            arguments = self._confine_file_argument(working_path, arguments, "path")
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

    def _confine_file_argument(self, working_path: str, arguments: dict[str, Any], field_name: str) -> dict[str, Any]:
        follow_symlinks = arguments.pop("follow_symlinks", False)
        if not isinstance(follow_symlinks, bool):
            raise ProtocolError("follow_symlinks must be a boolean")
        raw_path = arguments.get(field_name)
        if isinstance(raw_path, str) and raw_path.strip():
            resolved = resolve_confined_path(
                working_path,
                raw_path,
                follow_symlinks=follow_symlinks,
                must_exist=False,
            )
            arguments[field_name] = str(resolved.resolved_path)
        return arguments

    def _execute_checked_binary_file_operation(self, working_path: str, arguments: dict[str, Any]) -> str:
        phase = arguments.get("phase", "prepare")
        if phase == "cancel":
            transfer_id = require_non_empty_string(arguments.get("transfer_id"), "transfer_id")
            closed = self.reject_checked_file_download(transfer_id)
            return json.dumps(
                {"status": "cancelled", "transfer_id": transfer_id, "closed": closed},
                ensure_ascii=False,
            )
        if phase != "prepare":
            raise ProtocolError(f"Unsupported checked binary file phase: {phase!r}")
        raw_path = arguments.get("path") if "path" in arguments else arguments.get("file_path")
        target = require_non_empty_string(raw_path, "path")
        follow_symlinks = arguments.get("follow_symlinks", False)
        if not isinstance(follow_symlinks, bool):
            raise ProtocolError("follow_symlinks must be a boolean")
        hold_handle = arguments.get("hold_handle", True)
        if not isinstance(hold_handle, bool):
            raise ProtocolError("hold_handle must be a boolean")
        max_bytes = arguments.get("max_bytes", DEFAULT_MAX_FILE_BYTES)
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
            raise ProtocolError("max_bytes must be a non-negative integer")
        preview_bytes = arguments.get("preview_bytes", 0)
        if isinstance(preview_bytes, bool) or not isinstance(preview_bytes, int) or preview_bytes < 0:
            raise ProtocolError("preview_bytes must be a non-negative integer")
        transfer_id = arguments.get("transfer_id")
        if transfer_id is not None:
            transfer_id = require_non_empty_string(transfer_id, "transfer_id")
        metadata = self.prepare_checked_file_download(
            working_path,
            target,
            follow_symlinks=follow_symlinks,
            max_bytes=max_bytes,
            transfer_id=transfer_id,
            preview_bytes=preview_bytes,
            hold_handle=hold_handle,
        )
        return json.dumps(
            {
                "status": "prepared",
                "capability": CAPABILITY_CHECKED_BINARY_FILE_READ,
                "metadata": metadata.to_dict(),
            },
            ensure_ascii=False,
        )


def validate_working_path(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProtocolError("Remote WorkingPath must be a non-empty absolute path")
    path = os.path.normpath(value.strip())
    if not (ntpath.isabs(path) or posixpath.isabs(path)):
        raise ProtocolError(f"Remote WorkingPath must be an absolute path: {path}")
    if not os.path.isdir(path):
        raise ProtocolError(f"Remote WorkingPath directory does not exist: {path}")
    return path
