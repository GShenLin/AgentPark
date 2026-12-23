from __future__ import annotations

import os
from typing import Any

from ..node_memory_active_state import load_committed_active_memory_state
from ..node_memory_conversation import read_conversation
from ..node_memory_errors import NodeMemoryPersistenceFailure, raise_if_failures as _raise_if_failures
from ..node_memory_paths import (
    MEMORY_FILENAME,
    MESSAGES_FILENAME,
    active_paths as _active_paths,
    iter_archive_date_dirs as _iter_archive_date_dirs,
    node_memory_dir as _node_memory_dir,
)
from ..node_memory_records import (
    read_jsonl_records_for_roles,
    read_jsonl_records_reversed as _read_jsonl_records_reversed,
)
from ..node_memory_transaction import run_memory_transaction as _run_node_memory_transaction
from ..session_tree import filter_records_for_active_branch, has_session_tree


def load_node_conversation(memory_path: str, messages_path: str, *, running: bool, turn_id: str = "") -> list[dict]:
    return _run_node_memory_transaction(
        memory_path, messages_path,
        lambda: read_conversation(memory_path, messages_path, running=running, turn_id=turn_id),
    )


def read_node_memory_text(memory_path: str, messages_path: str, *, max_chars: int | None = 20000) -> str:
    return _run_node_memory_transaction(
        memory_path,
        messages_path,
        lambda: _read_node_memory_text_unlocked(memory_path, messages_path, max_chars=max_chars),
    )


def _read_node_memory_text_unlocked(memory_path: str, messages_path: str, *, max_chars: int | None = 20000) -> str:
    failures: list[NodeMemoryPersistenceFailure] = []
    if max_chars is None:
        limit = None
    else:
        try:
            limit = int(max_chars)
        except Exception:
            limit = 20000
        if limit <= 0:
            return ""

    chunks: list[str] = []
    node_dir = _node_memory_dir(memory_path, messages_path)
    for date_dir in _iter_archive_date_dirs(node_dir, reverse=False):
        path = os.path.join(date_dir, MEMORY_FILENAME)
        if not os.path.exists(path):
            continue
        try:
            text = _read_text(path)
        except Exception as exc:
            failures.append(
                NodeMemoryPersistenceFailure(
                    target="memory",
                    path=path,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
            continue
        if not text:
            continue
        chunks.append(text)

    current = _active_paths(node_dir)
    current_memory_path = current.get("memory_path") or ""
    if current_memory_path and os.path.exists(current_memory_path):
        try:
            chunks.append(_read_text(current_memory_path))
        except Exception as exc:
            failures.append(
                NodeMemoryPersistenceFailure(
                    target="memory",
                    path=current_memory_path,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
    _raise_if_failures(failures)
    text = "".join(chunks)
    if limit is None:
        return text
    return text[-limit:]


def load_recent_node_memory_records(
    memory_path: str,
    messages_path: str,
    *,
    limit: int | None,
    roles: set[str] | None = None,
) -> list[dict[str, Any]]:
    normalized_roles = {str(role or "").strip().lower() for role in roles} if roles is not None else None
    return _run_node_memory_transaction(
        memory_path,
        messages_path,
        lambda: _load_recent_node_memory_records_unlocked(
            memory_path,
            messages_path,
            limit=limit,
            roles=normalized_roles,
        ),
    )


def load_latest_node_memory_turn(
    memory_path: str,
    messages_path: str,
    *,
    materialize_roles: set[str] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Load the newest user turn and report whether it is the complete history."""
    committed = _load_latest_node_memory_turn_from_committed_prefix(
        memory_path,
        messages_path,
        materialize_roles=materialize_roles,
    )
    if committed is not None:
        return committed
    return _run_node_memory_transaction(
        memory_path,
        messages_path,
        lambda: _load_latest_node_memory_turn_unlocked(
            memory_path,
            messages_path,
            materialize_roles=materialize_roles,
        ),
    )


def _load_latest_node_memory_turn_from_committed_prefix(
    memory_path: str,
    messages_path: str,
    *,
    materialize_roles: set[str] | None,
) -> tuple[list[dict[str, Any]], bool] | None:
    node_dir = _node_memory_dir(memory_path, messages_path)
    current = _active_paths(node_dir)
    current_messages_path = current.get("messages_path") or ""
    if not current_messages_path:
        return None
    state = load_committed_active_memory_state(current_messages_path)
    if state is None:
        return None

    try:
        current_size = os.path.getsize(current_messages_path)
    except FileNotFoundError:
        current_size = 0
    if current_size < state.messages_size:
        return None

    archive_exists = any(
        os.path.isfile(os.path.join(date_dir, MESSAGES_FILENAME))
        for date_dir in _iter_archive_date_dirs(node_dir, reverse=True)
    )
    if state.record_count == 0:
        if archive_exists:
            return None
        return [], True

    output_reversed: list[dict[str, Any]] = []
    found_user = False
    for record in _read_jsonl_records_reversed(
        current_messages_path,
        materialize_roles=materialize_roles,
        max_bytes=state.messages_size,
    ):
        output_reversed.append(record)
        role = str(record.get("role") or "").strip().lower()
        if role in {"user", "human"}:
            found_user = True
            break
    if not found_user:
        return None
    history_complete = not archive_exists and state.user_starts == (0,)
    return list(reversed(output_reversed)), history_complete


def _load_latest_node_memory_turn_unlocked(
    memory_path: str,
    messages_path: str,
    *,
    materialize_roles: set[str] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    failures: list[NodeMemoryPersistenceFailure] = []
    output_reversed: list[dict[str, Any]] = []
    found_user = False

    node_dir = _node_memory_dir(memory_path, messages_path)
    current = _active_paths(node_dir)
    paths: list[str] = []
    current_messages_path = current.get("messages_path") or ""
    if current_messages_path and os.path.exists(current_messages_path):
        paths.append(current_messages_path)
    for date_dir in _iter_archive_date_dirs(node_dir, reverse=True):
        path = os.path.join(date_dir, MESSAGES_FILENAME)
        if os.path.exists(path):
            paths.append(path)

    for path in paths:
        try:
            for record in _read_jsonl_records_reversed(path, materialize_roles=materialize_roles):
                if found_user:
                    return list(reversed(output_reversed)), False
                output_reversed.append(record)
                role = str(record.get("role") or "").strip().lower()
                if role in {"user", "human"}:
                    found_user = True
        except Exception as exc:
            failures.append(
                NodeMemoryPersistenceFailure(
                    target="messages",
                    path=path,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )

    _raise_if_failures(failures)
    return list(reversed(output_reversed)), True


def _load_recent_node_memory_records_unlocked(
    memory_path: str,
    messages_path: str,
    *,
    limit: int | None,
    roles: set[str] | None,
) -> list[dict[str, Any]]:
    failures: list[NodeMemoryPersistenceFailure] = []
    node_dir = _node_memory_dir(memory_path, messages_path)
    current = _active_paths(node_dir)
    current_messages_path = current.get("messages_path") or ""
    if limit is None and roles is not None:
        records = []
        paths = [
            os.path.join(directory, MESSAGES_FILENAME)
            for directory in _iter_archive_date_dirs(node_dir, reverse=False)
        ]
        for path in [*paths, current_messages_path]:
            if not path or not os.path.exists(path):
                continue
            try:
                records.extend(read_jsonl_records_for_roles(path, roles))
            except Exception as exc:
                failures.append(NodeMemoryPersistenceFailure(
                    target="messages", path=path, error=f"{type(exc).__name__}: {exc}",
                ))
        _raise_if_failures(failures)
        return filter_records_for_active_branch(node_dir, records)

    tree_active = has_session_tree(node_dir)
    if limit is None:
        remaining = None
    else:
        try:
            remaining = int(limit)
        except Exception:
            remaining = 0
        if remaining <= 0:
            return []

    if tree_active:
        all_paths = [
            os.path.join(directory, MESSAGES_FILENAME)
            for directory in _iter_archive_date_dirs(node_dir, reverse=False)
        ]
        all_paths.append(current_messages_path)
        all_recs: list[dict[str, Any]] = []
        for path in all_paths:
            if not path or not os.path.exists(path):
                continue
            try:
                for rec in reversed(list(_read_jsonl_records_reversed(path))):
                    if roles is not None and str(rec.get("role") or "").strip().lower() not in roles:
                        continue
                    all_recs.append(rec)
            except Exception as exc:
                failures.append(NodeMemoryPersistenceFailure(target="messages", path=path, error=f"{type(exc).__name__}: {exc}"))
        _raise_if_failures(failures)
        projected = filter_records_for_active_branch(node_dir, all_recs)
        return projected[-remaining:] if remaining is not None else projected

    output_reversed: list[dict[str, Any]] = []
    if current_messages_path and os.path.exists(current_messages_path):
        try:
            for record in _read_jsonl_records_reversed(current_messages_path):
                if roles is not None and str(record.get("role") or "").strip().lower() not in roles:
                    continue
                output_reversed.append(record)
                if remaining is not None:
                    remaining -= 1
                if remaining is not None and remaining <= 0:
                    return list(reversed(output_reversed))
        except Exception as exc:
            failures.append(
                NodeMemoryPersistenceFailure(
                    target="messages",
                    path=current_messages_path,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )

    for date_dir in _iter_archive_date_dirs(node_dir, reverse=True):
        path = os.path.join(date_dir, MESSAGES_FILENAME)
        if not os.path.exists(path):
            continue
        try:
            for record in _read_jsonl_records_reversed(path):
                if roles is not None and str(record.get("role") or "").strip().lower() not in roles:
                    continue
                output_reversed.append(record)
                if remaining is not None:
                    remaining -= 1
                if remaining is not None and remaining <= 0:
                    return list(reversed(output_reversed))
        except Exception as exc:
            failures.append(
                NodeMemoryPersistenceFailure(
                    target="messages",
                    path=path,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
    _raise_if_failures(failures)
    return list(reversed(output_reversed))


def _read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()
