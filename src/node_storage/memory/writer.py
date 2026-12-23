from __future__ import annotations

from typing import Any

from src.file_transaction import append_text, touch_file
from src.message_protocol import envelope_text

from ..node_conversation_activity import record_conversation_commit
from ..node_memory_active_state import (
    advance_active_memory_state,
    load_active_memory_state,
    save_active_memory_state,
    state_from_records,
)
from ..node_memory_archive import enforce_active_memory_limit as _enforce_active_memory_limit_impl
from ..node_memory_archive_index import ArchiveIdIndex
from ..node_memory_errors import NodeMemoryPersistenceFailure, raise_if_failures as _raise_if_failures
from ..node_memory_limits import read_max_active_memory_entries as _read_max_active_memory_entries
from ..node_memory_markdown import render_memory_markdown_entry
from ..node_memory_paths import active_paths as _active_paths, node_memory_dir as _node_memory_dir
from ..node_memory_records import (
    append_jsonl_record as _append_jsonl_record,
    build_node_memory_record,
    read_record_ids,
    write_jsonl_records as _write_jsonl_records,
    write_markdown_records as _write_markdown_records,
)
from ..node_memory_transaction import run_memory_transaction as _run_node_memory_transaction, wait_for_memory_transaction
from ..node_tool_history import build_tool_call_history_envelope, build_tool_image_history_envelope
from ..session_tree import append_message_to_tree_unlocked
from .deletion import _clear_node_memory_unlocked


_ACTIVE_IDS = ArchiveIdIndex(max_files=64)


def ensure_node_memory_files(memory_path: str, messages_path: str) -> None:
    return _run_node_memory_transaction(
        memory_path,
        messages_path,
        lambda: _ensure_node_memory_files_unlocked(memory_path, messages_path),
    )


def _ensure_node_memory_files_unlocked(memory_path: str, messages_path: str) -> None:
    failures: list[NodeMemoryPersistenceFailure] = []
    current = current_node_memory_paths(memory_path, messages_path)
    for target, path in (("memory", current["memory_path"]), ("messages", current["messages_path"])):
        if not path:
            failures.append(NodeMemoryPersistenceFailure(target=target, path="", error="path is empty"))
            continue
        try:
            _touch_file(path)
        except Exception as exc:
            failures.append(
                NodeMemoryPersistenceFailure(target=target, path=path, error=f"{type(exc).__name__}: {exc}")
            )
    _raise_if_failures(failures)


def append_node_memory_entry(memory_path: str, messages_path: str, role: str, message: object) -> None:
    record = build_node_memory_record(role, message)
    payload = envelope_text(record)
    if not payload and not (record.get("parts") or []):
        return

    return _run_node_memory_transaction(
        memory_path,
        messages_path,
        lambda: _append_node_memory_record_unlocked(memory_path, messages_path, record),
    )


def append_node_memory_entry_once(memory_path: str, messages_path: str, role: str, message: object) -> bool:
    record = build_node_memory_record(role, message)
    record_id = str(record.get("id") or "").strip()
    payload = envelope_text(record)
    if not record_id or (not payload and not (record.get("parts") or [])):
        return False

    def append_if_missing() -> bool:
        paths = current_node_memory_paths(memory_path, messages_path)
        messages_file = paths.get("messages_path") or ""
        existing_ids = _ACTIVE_IDS.read(messages_file)
        if record_id in existing_ids:
            return False
        rotated = _append_node_memory_record_unlocked(memory_path, messages_path, record)
        if not rotated:
            _ACTIVE_IDS.remember(messages_file, existing_ids.union((record_id,)))
        return True

    return _run_node_memory_transaction(memory_path, messages_path, append_if_missing)


def _append_node_memory_record_unlocked(memory_path: str, messages_path: str, record: dict[str, Any]) -> bool:
    failures: list[NodeMemoryPersistenceFailure] = []
    paths = current_node_memory_paths(memory_path, messages_path)
    try:
        active_state = load_active_memory_state(paths["messages_path"])
    except Exception as exc:
        failures.append(
            NodeMemoryPersistenceFailure(
                target="active_state",
                path=paths["messages_path"],
                error=f"{type(exc).__name__}: {exc}",
            )
        )
        _raise_if_failures(failures)
        return False
    _append_messages_record(paths["messages_path"], record, failures)
    _append_markdown_record(paths["memory_path"], record, failures)
    rotated = False
    if not failures:
        append_message_to_tree_unlocked(_node_memory_dir(memory_path, messages_path), record)
        active_state = advance_active_memory_state(active_state, record, paths["messages_path"])
        rotated = _enforce_active_memory_limit(memory_path, messages_path, failures, active_state=active_state)
    _raise_if_failures(failures)
    record_conversation_commit(_node_memory_dir(memory_path, messages_path))
    return rotated


def append_node_tool_call_entry(memory_path: str, messages_path: str, event: dict[str, Any]) -> None:
    if not isinstance(event, dict):
        return
    append_node_memory_entry(memory_path, messages_path, "tool", build_tool_call_history_envelope(event))
    image_envelope = build_tool_image_history_envelope(event)
    if image_envelope is not None:
        append_node_memory_entry_once(memory_path, messages_path, "assistant_progress", image_envelope)


def replace_node_memory_records(
    memory_path: str,
    messages_path: str,
    records: list[dict[str, Any]],
) -> int:
    if not isinstance(records, list) or any(not isinstance(record, dict) for record in records):
        raise TypeError("node memory replacement records must be an array of objects")
    normalized = [
        build_node_memory_record(str(record.get("role") or "assistant"), record)
        for record in records
    ]

    def replace() -> int:
        _clear_node_memory_unlocked(memory_path, messages_path)
        if not normalized:
            return 0
        failures: list[NodeMemoryPersistenceFailure] = []
        current = current_node_memory_paths(memory_path, messages_path)
        try:
            _write_jsonl_records(current["messages_path"], normalized)
        except Exception as exc:
            failures.append(
                NodeMemoryPersistenceFailure(
                    target="messages",
                    path=current["messages_path"],
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
        try:
            _write_markdown_records(current["memory_path"], normalized)
        except Exception as exc:
            failures.append(
                NodeMemoryPersistenceFailure(
                    target="memory",
                    path=current["memory_path"],
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
        if not failures:
            try:
                active_state = state_from_records(normalized, current["messages_path"])
                save_active_memory_state(current["messages_path"], active_state)
                _enforce_active_memory_limit(
                    memory_path,
                    messages_path,
                    failures,
                    active_state=active_state,
                )
            except Exception as exc:
                failures.append(
                    NodeMemoryPersistenceFailure(
                        target="active_state",
                        path=current["messages_path"],
                        error=f"{type(exc).__name__}: {exc}",
                    )
                )
        _raise_if_failures(failures)
        return len(normalized)

    return _run_node_memory_transaction(memory_path, messages_path, replace)


def current_node_memory_paths(memory_path: str, messages_path: str) -> dict[str, str]:
    return _active_paths(_node_memory_dir(memory_path, messages_path))


def node_memory_paths_for_record(memory_path: str, messages_path: str, record: dict[str, Any]) -> dict[str, str]:
    return current_node_memory_paths(memory_path, messages_path)


def wait_for_node_memory_idle(memory_path: str, messages_path: str) -> None:
    node_dir = _node_memory_dir(memory_path, messages_path)
    if node_dir:
        wait_for_memory_transaction(node_dir)


def _append_messages_record(
    messages_path: str,
    record: dict[str, Any],
    failures: list[NodeMemoryPersistenceFailure],
) -> None:
    if not messages_path:
        failures.append(NodeMemoryPersistenceFailure(target="messages", path="", error="path is empty"))
        return
    try:
        _append_jsonl_record(messages_path, record)
    except Exception as exc:
        failures.append(
            NodeMemoryPersistenceFailure(
                target="messages",
                path=messages_path,
                error=f"{type(exc).__name__}: {exc}",
            )
        )


def _append_markdown_record(
    memory_path: str,
    record: dict[str, Any],
    failures: list[NodeMemoryPersistenceFailure],
) -> None:
    if not memory_path:
        failures.append(NodeMemoryPersistenceFailure(target="memory", path="", error="path is empty"))
        return
    try:
        append_text(memory_path, render_memory_markdown_entry(record))
    except Exception as exc:
        failures.append(
            NodeMemoryPersistenceFailure(
                target="memory",
                path=memory_path,
                error=f"{type(exc).__name__}: {exc}",
            )
        )


def _enforce_active_memory_limit(
    memory_path: str,
    messages_path: str,
    failures: list[NodeMemoryPersistenceFailure],
    *,
    active_state,
) -> bool:
    return _enforce_active_memory_limit_impl(
        memory_path,
        messages_path,
        failures,
        max_entries_reader=_read_max_active_memory_entries,
        active_state=active_state,
    )


def _touch_file(path: str) -> None:
    touch_file(path)
