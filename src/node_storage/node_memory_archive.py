from __future__ import annotations

import json
import os
from collections.abc import Callable

from src.file_transaction import append_text

from .node_memory_errors import NodeMemoryPersistenceFailure
from .node_memory_archive_index import ArchiveIdIndex
from .node_memory_active_state import ActiveMemoryState
from .node_memory_active_state import save_active_memory_state
from .node_memory_active_state import state_from_records
from .node_memory_markdown import render_memory_markdown_entry
from .node_memory_paths import active_paths
from .node_memory_paths import archive_paths_for_date
from .node_memory_paths import node_memory_dir
from .node_memory_paths import record_date
from .node_memory_records import read_jsonl_records
from .node_memory_records import write_jsonl_records
from .node_memory_records import write_markdown_records


_ARCHIVE_IDS = ArchiveIdIndex()


def enforce_active_memory_limit(
    memory_path: str,
    messages_path: str,
    failures: list[NodeMemoryPersistenceFailure],
    *,
    max_entries_reader: Callable[[], int],
    active_state: ActiveMemoryState,
) -> bool:
    current = active_paths(node_memory_dir(memory_path, messages_path))
    active_messages_path = current.get("messages_path") or ""
    if not active_messages_path or not os.path.exists(active_messages_path):
        return False
    max_entries = max_entries_reader()
    if active_state.record_count <= max_entries:
        _save_active_state(active_messages_path, active_state, failures)
        return False

    node_dir = node_memory_dir(memory_path, messages_path)
    archive_end = _archive_end_for_complete_turns(active_state, max_entries)
    if archive_end <= 0:
        _save_active_state(active_messages_path, active_state, failures)
        return False
    records = read_jsonl_records(active_messages_path)
    if len(records) != active_state.record_count:
        failures.append(
            NodeMemoryPersistenceFailure(
                target="active_state",
                path=active_messages_path,
                error=(
                    "record count mismatch: "
                    f"state={active_state.record_count}, file={len(records)}"
                ),
            )
        )
        return False
    records_to_archive = records[:archive_end]
    active_records = records[archive_end:]
    archive_records(node_dir, records_to_archive, failures)
    if failures:
        return False
    rewrite_active_records(current, active_records, failures)
    if failures:
        return False
    _save_active_state(
        active_messages_path,
        state_from_records(active_records, active_messages_path),
        failures,
    )
    return True


def _archive_end_for_complete_turns(state: ActiveMemoryState, max_entries: int) -> int:
    """Choose an archive boundary without splitting the newest user turn.

    Small configured limits (<= 20) preserve exact counts; larger limits archive
    down to half capacity at a user-turn boundary to amortize file rewrites.
    """
    limit = max(1, int(max_entries))
    if state.record_count <= limit:
        return 0
    target_retain = limit if limit <= 20 else max(20, limit // 2)
    overflow = state.record_count - target_retain
    if overflow <= 0:
        return 0

    user_starts = state.user_starts
    if not user_starts:
        return overflow

    for index in user_starts:
        if index > 0 and index >= overflow:
            return index

    latest_turn_start = user_starts[-1]
    return latest_turn_start if latest_turn_start > 0 else 0


def _save_active_state(
    messages_path: str,
    state: ActiveMemoryState,
    failures: list[NodeMemoryPersistenceFailure],
) -> None:
    try:
        save_active_memory_state(messages_path, state)
    except Exception as exc:
        failures.append(
            NodeMemoryPersistenceFailure(
                target="active_state",
                path=messages_path,
                error=f"{type(exc).__name__}: {exc}",
            )
        )


def archive_records(
    node_dir: str,
    records: list[dict],
    failures: list[NodeMemoryPersistenceFailure],
) -> None:
    if not records:
        return
    if not node_dir:
        failures.append(NodeMemoryPersistenceFailure(target="archive", path="", error="node memory dir is empty"))
        return
    try:
        records_by_date: dict[str, list[dict]] = {}
        for record in records:
            records_by_date.setdefault(record_date(record), []).append(record)
        for date_text, date_records in records_by_date.items():
            paths = archive_paths_for_date(node_dir, date_text)
            existing_ids = _ARCHIVE_IDS.read(paths["messages_path"])
            added_ids: set[str] = set()
            additions = []
            for record in date_records:
                record_id = str(record.get("id") or "").strip()
                if record_id and (record_id in existing_ids or record_id in added_ids):
                    continue
                additions.append(record)
                if record_id:
                    added_ids.add(record_id)
            if not additions:
                continue
            jsonl = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in additions)
            markdown = "".join(render_memory_markdown_entry(record) for record in additions)
            append_text(paths["messages_path"], jsonl)
            append_text(paths["memory_path"], markdown)
            _ARCHIVE_IDS.remember(paths["messages_path"], existing_ids.union(added_ids))
    except Exception as exc:
        failures.append(
            NodeMemoryPersistenceFailure(
                target="archive",
                path=node_dir,
                error=f"{type(exc).__name__}: {exc}",
            )
        )


def rewrite_active_records(
    paths: dict[str, str],
    records: list[dict],
    failures: list[NodeMemoryPersistenceFailure],
) -> None:
    try:
        write_jsonl_records(paths.get("messages_path") or "", records)
    except Exception as exc:
        failures.append(
            NodeMemoryPersistenceFailure(
                target="messages",
                path=paths.get("messages_path") or "",
                error=f"{type(exc).__name__}: {exc}",
            )
        )
    try:
        write_markdown_records(paths.get("memory_path") or "", records)
    except Exception as exc:
        failures.append(
            NodeMemoryPersistenceFailure(
                target="memory",
                path=paths.get("memory_path") or "",
                error=f"{type(exc).__name__}: {exc}",
            )
        )
