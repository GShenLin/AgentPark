from __future__ import annotations

import os
from typing import Any

from ..memory_hooks import notify_memory_invalidated
from ..node_memory_active_state import save_active_memory_state, state_from_records
from ..node_memory_errors import NodeMemoryPersistenceFailure, raise_if_failures as _raise_if_failures
from ..node_memory_paths import active_paths as _active_paths, node_memory_dir as _node_memory_dir
from ..node_memory_records import (
    read_jsonl_records as _read_jsonl_records,
    write_jsonl_records as _write_jsonl_records,
    write_markdown_records as _write_markdown_records,
)
from ..node_memory_transaction import run_memory_transaction as _run_node_memory_transaction


def restore_node_memory_records(memory_path: str, messages_path: str, snapshots: list[dict[str, Any]]) -> int:
    return _run_node_memory_transaction(
        memory_path,
        messages_path,
        lambda: _restore_node_memory_records_unlocked(memory_path, messages_path, snapshots),
    )


def _restore_node_memory_records_unlocked(
    memory_path: str,
    messages_path: str,
    snapshots: list[dict[str, Any]],
) -> int:
    node_dir = _node_memory_dir(memory_path, messages_path)
    notify_memory_invalidated(node_dir, reset=False)
    failures: list[NodeMemoryPersistenceFailure] = []
    current_messages_path = _active_paths(node_dir)["messages_path"]
    restored = 0
    pending_writes: dict[str, tuple[str, list[dict[str, Any]], int]] = {}
    for snapshot in snapshots:
        if not isinstance(snapshot, dict):
            continue
        messages_file = str(snapshot.get("messages_path") or "").strip()
        memory_file = str(snapshot.get("memory_path") or "").strip()
        records_to_restore = snapshot.get("records")
        if not messages_file or not isinstance(records_to_restore, list):
            continue
        try:
            prior = pending_writes.get(messages_file)
            records = prior[1] if prior else (_read_jsonl_records(messages_file) if os.path.exists(messages_file) else [])
            existing_ids = {str(record.get("id") or "").strip() for record in records}
            additions = [
                record
                for record in records_to_restore
                if isinstance(record, dict) and str(record.get("id") or "").strip() not in existing_ids
            ]
            if additions:
                next_records = records + additions
                next_records.sort(key=lambda item: str(item.get("created_at") or ""))
                # IDs preserve source order even when messages share a timestamp.
                order = snapshot.get("original_order")
                if isinstance(order, list):
                    ranks = {key: index for index, key in enumerate(order)}
                    next_records.sort(key=lambda item: ranks.get(str(item.get("id") or ""), len(ranks)))
                pending_writes[messages_file] = (memory_file, next_records, len(additions) + (prior[2] if prior else 0))
        except Exception as exc:
            failures.append(
                NodeMemoryPersistenceFailure(
                    target="restore",
                    path=messages_file,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
    _raise_if_failures(failures)
    for messages_file, (memory_file, next_records, addition_count) in pending_writes.items():
        try:
            _write_jsonl_records(messages_file, next_records)
            _write_markdown_records(memory_file, next_records)
            if os.path.normcase(os.path.abspath(messages_file)) == os.path.normcase(os.path.abspath(current_messages_path)):
                save_active_memory_state(messages_file, state_from_records(next_records, messages_file))
            restored += addition_count
        except Exception as exc:
            failures.append(
                NodeMemoryPersistenceFailure(
                    target="restore",
                    path=messages_file,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
    _raise_if_failures(failures)
    return restored
