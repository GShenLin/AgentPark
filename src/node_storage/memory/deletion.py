from __future__ import annotations

import os
from typing import Any

from src.conversation_context.checkpoint import clear_checkpoint
from src.file_transaction import atomic_write_text

from ..memory_hooks import (
    notify_conversation_cleared,
    notify_memory_cleared,
    notify_memory_invalidated,
)
from ..node_memory_active_state import save_active_memory_state, state_from_records
from ..node_memory_errors import NodeMemoryPersistenceFailure, raise_if_failures as _raise_if_failures
from ..node_memory_paths import (
    MEMORY_FILENAME,
    MESSAGES_FILENAME,
    active_paths as _active_paths,
    iter_archive_date_dirs as _iter_archive_date_dirs,
    node_memory_dir as _node_memory_dir,
)
from ..node_memory_records import (
    read_jsonl_records as _read_jsonl_records,
    write_jsonl_records as _write_jsonl_records,
    write_markdown_records as _write_markdown_records,
)
from ..node_memory_transaction import run_memory_transaction as _run_node_memory_transaction
from ..session_tree import clear_session_tree_unlocked


def clear_node_memory(memory_path: str, messages_path: str) -> int:
    return _run_node_memory_transaction(
        memory_path,
        messages_path,
        lambda: _clear_node_memory_unlocked(memory_path, messages_path),
    )


def _clear_node_memory_unlocked(memory_path: str, messages_path: str) -> int:
    node_dir = _node_memory_dir(memory_path, messages_path)
    notify_memory_cleared(node_dir)
    notify_memory_invalidated(node_dir, reset=True)
    return _clear_conversation_unlocked(memory_path, messages_path)


def clear_conversation_history(memory_path: str, messages_path: str) -> int:
    """Remove conversation records without resetting node-wide knowledge and imports."""
    def clear() -> int:
        notify_memory_invalidated(_node_memory_dir(memory_path, messages_path), reset=False)
        return _clear_conversation_unlocked(memory_path, messages_path)

    return _run_node_memory_transaction(memory_path, messages_path, clear)


def _clear_conversation_unlocked(memory_path: str, messages_path: str) -> int:
    failures: list[NodeMemoryPersistenceFailure] = []
    node_dir = _node_memory_dir(memory_path, messages_path)
    if not node_dir:
        failures.append(NodeMemoryPersistenceFailure(target="memory", path="", error="node memory dir is empty"))
        _raise_if_failures(failures)
        return 0

    clear_checkpoint(node_dir)
    clear_session_tree_unlocked(node_dir)
    notify_conversation_cleared(node_dir)

    paths_to_clear: set[str] = set()
    for date_dir in _iter_archive_date_dirs(node_dir, reverse=False):
        paths_to_clear.add(os.path.join(date_dir, MEMORY_FILENAME))
        paths_to_clear.add(os.path.join(date_dir, MESSAGES_FILENAME))

    current = _active_paths(node_dir)
    paths_to_clear.add(current["memory_path"])
    paths_to_clear.add(current["messages_path"])

    cleared = 0
    for target_path in sorted(path for path in paths_to_clear if path):
        try:
            parent = os.path.dirname(target_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            atomic_write_text(target_path, "")
            cleared += 1
        except Exception as exc:
            failures.append(
                NodeMemoryPersistenceFailure(
                    target="clear",
                    path=target_path,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
    if not failures:
        try:
            sync_index = os.path.join(node_dir, ".sync-index.json")
            if os.path.exists(sync_index):
                atomic_write_text(sync_index, "{}\n")
            save_active_memory_state(current["messages_path"], state_from_records([], current["messages_path"]))
        except Exception as exc:
            failures.append(
                NodeMemoryPersistenceFailure(
                    target="clear_state",
                    path=current["messages_path"],
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
    _raise_if_failures(failures)
    return cleared


def delete_node_memory_record(
    memory_path: str,
    messages_path: str,
    message_id: str,
    *,
    capture_deleted: bool = False,
) -> dict[str, Any]:
    target_id = str(message_id or "").strip()
    if not target_id:
        return {"deleted": 0}
    return _run_node_memory_transaction(
        memory_path,
        messages_path,
        lambda: _delete_node_memory_record_unlocked(
            memory_path,
            messages_path,
            target_id,
            capture_deleted=capture_deleted,
        ),
    )


def _delete_node_memory_record_unlocked(
    memory_path: str,
    messages_path: str,
    message_id: str,
    *,
    capture_deleted: bool,
) -> dict[str, Any]:
    node_dir = _node_memory_dir(memory_path, messages_path)
    notify_memory_invalidated(node_dir, reset=False)
    failures: list[NodeMemoryPersistenceFailure] = []
    if not node_dir:
        failures.append(NodeMemoryPersistenceFailure(target="memory", path="", error="node memory dir is empty"))
        _raise_if_failures(failures)
        return {"deleted": 0}

    deleted = 0
    deleted_records: list[dict[str, Any]] = []
    record_paths: list[dict[str, str]] = [
        {"memory_path": os.path.join(date_dir, MEMORY_FILENAME), "messages_path": os.path.join(date_dir, MESSAGES_FILENAME)}
        for date_dir in _iter_archive_date_dirs(node_dir, reverse=False)
    ]
    current = _active_paths(node_dir)
    record_paths.append(current)

    seen_messages_paths: set[str] = set()
    for paths in record_paths:
        messages_file = paths.get("messages_path") or ""
        if not messages_file or messages_file in seen_messages_paths or not os.path.exists(messages_file):
            continue
        seen_messages_paths.add(messages_file)
        try:
            records = _read_jsonl_records(messages_file)
        except Exception as exc:
            failures.append(
                NodeMemoryPersistenceFailure(
                    target="messages",
                    path=messages_file,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
            continue

        removed_records = [record for record in records if str(record.get("id") or "").strip() == message_id]
        next_records = [record for record in records if str(record.get("id") or "").strip() != message_id]
        removed = len(records) - len(next_records)
        if removed <= 0:
            continue
        try:
            _write_jsonl_records(messages_file, next_records)
            _write_markdown_records(paths.get("memory_path") or "", next_records)
            if os.path.normcase(os.path.abspath(messages_file)) == os.path.normcase(
                os.path.abspath(current["messages_path"])
            ):
                save_active_memory_state(messages_file, state_from_records(next_records, messages_file))
            deleted += removed
            if capture_deleted:
                deleted_records.append(
                    {
                        "memory_path": paths.get("memory_path") or "",
                        "messages_path": messages_file,
                        "records": removed_records,
                        "original_order": [str(record.get("id") or "") for record in records],
                    }
                )
        except Exception as exc:
            failures.append(
                NodeMemoryPersistenceFailure(
                    target="delete",
                    path=messages_file,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )

    _raise_if_failures(failures)
    return {"deleted": deleted, "records": deleted_records}


def delete_node_memory_turn(
    memory_path: str,
    messages_path: str,
    user_message_id: str,
    *,
    capture_deleted: bool = False,
) -> dict[str, Any]:
    target_id = str(user_message_id or "").strip()
    if not target_id:
        return {"deleted": 0, "message_ids": [], "records": []}
    return _run_node_memory_transaction(
        memory_path,
        messages_path,
        lambda: _delete_node_memory_turn_unlocked(
            memory_path,
            messages_path,
            target_id,
            capture_deleted=capture_deleted,
        ),
    )


def _delete_node_memory_turn_unlocked(
    memory_path: str,
    messages_path: str,
    user_message_id: str,
    *,
    capture_deleted: bool,
) -> dict[str, Any]:
    node_dir = _node_memory_dir(memory_path, messages_path)
    notify_memory_invalidated(node_dir, reset=False)
    failures: list[NodeMemoryPersistenceFailure] = []
    current = _active_paths(node_dir)
    current_messages_path = current["messages_path"]
    if not node_dir:
        failures.append(NodeMemoryPersistenceFailure(target="memory", path="", error="node memory dir is empty"))
        _raise_if_failures(failures)
        return {"deleted": 0, "message_ids": [], "records": []}

    record_paths: list[dict[str, str]] = [
        {"memory_path": os.path.join(date_dir, MEMORY_FILENAME), "messages_path": os.path.join(date_dir, MESSAGES_FILENAME)}
        for date_dir in _iter_archive_date_dirs(node_dir, reverse=False)
    ]
    record_paths.append(current)

    files: list[dict[str, Any]] = []
    all_records: list[tuple[int, int, dict[str, Any]]] = []
    seen_messages_paths: set[str] = set()
    for paths in record_paths:
        messages_file = paths.get("messages_path") or ""
        if not messages_file or messages_file in seen_messages_paths or not os.path.exists(messages_file):
            continue
        seen_messages_paths.add(messages_file)
        try:
            records = _read_jsonl_records(messages_file)
        except Exception as exc:
            failures.append(
                NodeMemoryPersistenceFailure(
                    target="messages",
                    path=messages_file,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
            continue
        file_index = len(files)
        files.append(
            {
                "memory_path": paths.get("memory_path") or "",
                "messages_path": messages_file,
                "records": records,
            }
        )
        all_records.extend((file_index, record_index, record) for record_index, record in enumerate(records))

    _raise_if_failures(failures)
    turn_start = -1
    for index, (_file_index, _record_index, record) in enumerate(all_records):
        if str(record.get("id") or "").strip() != user_message_id:
            continue
        role = str(record.get("role") or "").strip().lower()
        if role not in {"user", "human"}:
            return {"deleted": 0, "message_ids": [], "records": []}
        turn_start = index
        break
    if turn_start < 0:
        return {"deleted": 0, "message_ids": [], "records": []}

    turn_end = len(all_records)
    for index in range(turn_start + 1, len(all_records)):
        role = str(all_records[index][2].get("role") or "").strip().lower()
        if role in {"user", "human"}:
            turn_end = index
            break

    delete_positions: dict[int, set[int]] = {}
    deleted_ids: list[str] = []
    deleted_records: list[dict[str, Any]] = []
    for file_index, record_index, record in all_records[turn_start:turn_end]:
        if record.get("role") == "voice":
            continue
        delete_positions.setdefault(file_index, set()).add(record_index)
        record_id = str(record.get("id") or "").strip()
        if record_id:
            deleted_ids.append(record_id)

    pending_writes: list[tuple[str, str, list[dict[str, Any]], list[dict[str, Any]]]] = []
    for file_index, positions in delete_positions.items():
        item = files[file_index]
        records = item["records"]
        removed = [record for index, record in enumerate(records) if index in positions]
        remaining = [record for index, record in enumerate(records) if index not in positions]
        pending_writes.append((item["messages_path"], item["memory_path"], remaining, removed))

    originals = {
        str(files[file_index]["messages_path"]): list(files[file_index]["records"])
        for file_index, positions in delete_positions.items()
        if positions
    }
    attempted: list[tuple[str, str]] = []
    try:
        for messages_file, memory_file, remaining, removed in pending_writes:
            attempted.append((messages_file, memory_file))
            _write_jsonl_records(messages_file, remaining)
            _write_markdown_records(memory_file, remaining)
            if os.path.normcase(os.path.abspath(messages_file)) == os.path.normcase(os.path.abspath(current_messages_path)):
                save_active_memory_state(messages_file, state_from_records(remaining, messages_file))
            if capture_deleted:
                deleted_records.append(
                    {
                        "memory_path": memory_file,
                        "messages_path": messages_file,
                        "records": removed,
                        "original_order": [str(record.get("id") or "") for record in originals[messages_file]],
                    }
                )
    except Exception as exc:
        rollback_failures: list[NodeMemoryPersistenceFailure] = []
        for messages_file, memory_file in attempted:
            try:
                original = originals[messages_file]
                _write_jsonl_records(messages_file, original)
                _write_markdown_records(memory_file, original)
                if os.path.normcase(os.path.abspath(messages_file)) == os.path.normcase(os.path.abspath(current_messages_path)):
                    save_active_memory_state(messages_file, state_from_records(original, messages_file))
            except Exception as rollback_exc:
                rollback_failures.append(
                    NodeMemoryPersistenceFailure(
                        target="delete_turn_rollback",
                        path=messages_file,
                        error=f"{type(rollback_exc).__name__}: {rollback_exc}",
                    )
                )
        failures.append(
            NodeMemoryPersistenceFailure(
                target="delete_turn",
                path=attempted[-1][0] if attempted else "",
                error=f"{type(exc).__name__}: {exc}",
            )
        )
        failures.extend(rollback_failures)
        _raise_if_failures(failures)

    return {
        "deleted": sum(len(item[3]) for item in pending_writes),
        "message_ids": list(dict.fromkeys(deleted_ids)),
        "records": deleted_records,
    }
