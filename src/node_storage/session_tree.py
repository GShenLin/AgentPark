"""Crash-safe transactional operations and branch projection for tree JSONL sessions."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from typing import Any
import uuid

from src.file_transaction import append_text, atomic_write_text
from src.message_protocol import envelope_text, now_text

from .node_memory_paths import (
    MESSAGES_FILENAME,
    active_paths,
    iter_archive_date_dirs,
    node_memory_dir,
)
from .node_memory_records import read_jsonl_records
from .node_memory_transaction import run_memory_transaction
from .session_tree_model import (
    SESSION_TREE_FILENAME,
    SESSION_TREE_VERSION,
    SessionTreeCache,
    SessionTreeSnapshot,
    build_snapshot_from_entries,
)

_tree_cache = SessionTreeCache(maxsize=128)


def session_tree_path(node_dir: str) -> str:
    return os.path.join(node_dir, SESSION_TREE_FILENAME)


def has_session_tree(node_dir: str) -> bool:
    return bool(node_dir) and os.path.isfile(session_tree_path(node_dir))


def _all_linear_records(node_dir: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for date_dir in iter_archive_date_dirs(node_dir, reverse=False):
        path = os.path.join(date_dir, MESSAGES_FILENAME)
        if os.path.isfile(path):
            records.extend(read_jsonl_records(path))
    active = active_paths(node_dir)["messages_path"]
    if active and os.path.isfile(active):
        records.extend(read_jsonl_records(active))
    return records


def _record_to_tree_entry(record: dict[str, Any], parent_id: str | None) -> dict[str, Any]:
    preview = envelope_text(record).strip().replace("\r\n", "\n")[:160]
    return {
        "type": "message_ref",
        "id": str(record["id"]),
        "parent_id": parent_id,
        "role": str(record.get("role") or ""),
        "trace_id": str(record.get("trace_id") or ""),
        "created_at": str(record.get("created_at") or now_text()),
        "preview": preview,
    }


def _bootstrap_entries_from_messages(node_dir: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = [
        {"type": "header", "version": SESSION_TREE_VERSION, "created_at": now_text()}
    ]
    prev_id: str | None = None
    seen: set[str] = set()
    for rec in _all_linear_records(node_dir):
        rid = str(rec.get("id") or "").strip()
        if not rid or rid in seen:
            continue
        seen.add(rid)
        entries.append(_record_to_tree_entry(rec, prev_id))
        prev_id = rid
    return entries


def _ensure_tree_file_unlocked(node_dir: str) -> str:
    path = session_tree_path(node_dir)
    if not os.path.isfile(path):
        entries = _bootstrap_entries_from_messages(node_dir)
        payload = "".join(json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n" for e in entries)
        atomic_write_text(path, payload)
        _tree_cache.invalidate(path)
    return path


def _append_tree_entry_unlocked(node_dir: str, entry: dict[str, Any]) -> None:
    path = _ensure_tree_file_unlocked(node_dir)
    append_text(path, json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
    _tree_cache.invalidate(path)


def append_message_to_tree_unlocked(node_dir: str, record: dict[str, Any]) -> None:
    """Link an appended messages.jsonl record into session_tree.jsonl if branching is active."""
    if not has_session_tree(node_dir):
        return
    path = session_tree_path(node_dir)
    snap = _tree_cache.get_or_load(path)
    rid = str(record.get("id") or "").strip()
    if not rid or rid in snap.nodes:
        return
    entry = _record_to_tree_entry(record, snap.active_leaf_id)
    append_text(path, json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
    _tree_cache.invalidate(path)


def clear_session_tree_unlocked(node_dir: str) -> None:
    path = session_tree_path(node_dir)
    if os.path.isfile(path):
        try:
            os.remove(path)
        except OSError:
            pass
    _tree_cache.invalidate(path)


def load_session_tree(memory_path: str, messages_path: str) -> SessionTreeSnapshot:
    node_dir = node_memory_dir(memory_path, messages_path)
    if has_session_tree(node_dir):
        return _tree_cache.get_or_load(session_tree_path(node_dir))
    return build_snapshot_from_entries(_bootstrap_entries_from_messages(node_dir))


def switch_branch(
    memory_path: str,
    messages_path: str,
    target_id: str | None,
    *,
    summary: str | None = None,
    read_files: list[str] | tuple[str, ...] = (),
    modified_files: list[str] | tuple[str, ...] = (),
) -> SessionTreeSnapshot:
    """In-place O(1) append-only branch switch (with optional branch summary)."""
    def _do() -> SessionTreeSnapshot:
        node_dir = node_memory_dir(memory_path, messages_path)
        path = _ensure_tree_file_unlocked(node_dir)
        snap = _tree_cache.get_or_load(path)
        if target_id is not None and target_id not in snap.nodes:
            raise KeyError(f"Branch target node not found: {target_id}")
        old_leaf = snap.active_leaf_id
        _append_tree_entry_unlocked(node_dir, {
            "type": "branch_head",
            "leaf_id": target_id,
            "from_id": old_leaf,
            "created_at": now_text(),
        })
        if isinstance(summary, str) and summary.strip():
            _append_tree_entry_unlocked(node_dir, {
                "type": "branch_summary",
                "id": f"bs_{uuid.uuid4().hex[:12]}",
                "parent_id": target_id,
                "from_id": old_leaf,
                "summary": summary.strip(),
                "read_files": list(read_files),
                "modified_files": list(modified_files),
                "created_at": now_text(),
                "preview": summary.strip()[:160],
            })
        return _tree_cache.get_or_load(path)

    return run_memory_transaction(memory_path, messages_path, _do)


def record_context_edit(
    memory_path: str,
    messages_path: str,
    target_id: str,
    replacement: str | None,
) -> SessionTreeSnapshot:
    """Durably omit (replacement=None) or replace a historical entry on the active branch."""
    def _do() -> SessionTreeSnapshot:
        node_dir = node_memory_dir(memory_path, messages_path)
        path = _ensure_tree_file_unlocked(node_dir)
        snap = _tree_cache.get_or_load(path)
        if target_id not in snap.nodes:
            raise KeyError(f"Context edit target node not found: {target_id}")
        _append_tree_entry_unlocked(node_dir, {
            "type": "context_edit",
            "id": f"ce_{uuid.uuid4().hex[:12]}",
            "branch_leaf_id": snap.active_leaf_id,
            "target_id": target_id,
            "replacement": replacement,
            "created_at": now_text(),
        })
        return _tree_cache.get_or_load(path)

    return run_memory_transaction(memory_path, messages_path, _do)


def record_compaction(
    memory_path: str,
    messages_path: str,
    *,
    summary: str,
    first_kept_id: str | None,
    tokens_before: int = 0,
    read_files: list[str] | tuple[str, ...] = (),
    modified_files: list[str] | tuple[str, ...] = (),
) -> SessionTreeSnapshot:
    """Append a branch-scoped compaction checkpoint with deterministic touched-file tracking."""
    def _do() -> SessionTreeSnapshot:
        node_dir = node_memory_dir(memory_path, messages_path)
        path = _ensure_tree_file_unlocked(node_dir)
        snap = _tree_cache.get_or_load(path)
        _append_tree_entry_unlocked(node_dir, {
            "type": "compaction",
            "id": f"cmp_{uuid.uuid4().hex[:12]}",
            "parent_id": snap.active_leaf_id,
            "first_kept_id": first_kept_id,
            "tokens_before": int(tokens_before),
            "summary": summary,
            "read_files": list(read_files),
            "modified_files": list(modified_files),
            "created_at": now_text(),
            "preview": summary.strip()[:160],
        })
        return _tree_cache.get_or_load(path)

    return run_memory_transaction(memory_path, messages_path, _do)


def set_node_label(
    memory_path: str,
    messages_path: str,
    target_id: str,
    label: str | None,
) -> SessionTreeSnapshot:
    """Attach or clear a bookmark label on any tree node (last-write-wins)."""
    def _do() -> SessionTreeSnapshot:
        node_dir = node_memory_dir(memory_path, messages_path)
        path = _ensure_tree_file_unlocked(node_dir)
        snap = _tree_cache.get_or_load(path)
        if target_id not in snap.nodes:
            raise KeyError(f"Label target node not found: {target_id}")
        _append_tree_entry_unlocked(node_dir, {
            "type": "label",
            "target_id": target_id,
            "label": label.strip() if isinstance(label, str) and label.strip() else None,
            "created_at": now_text(),
        })
        return _tree_cache.get_or_load(path)

    return run_memory_transaction(memory_path, messages_path, _do)


def filter_locations_for_active_branch(node_dir: str, locations: list[Any]) -> list[Any]:
    """O(1) fast-path: project RecordLocations onto active branch with branch-local context_edits."""
    if not has_session_tree(node_dir):
        return locations
    snap = _tree_cache.get_or_load(session_tree_path(node_dir))
    edits = snap.branch_context_edits
    filtered = []
    for loc in locations:
        rid = loc.record_id
        if rid in snap.nodes and rid not in snap.active_path_set:
            continue
        if rid in edits:
            replacement = edits[rid]
            if replacement is None:
                continue
            if loc.body is not None:
                body = {**loc.body, "parts": [{"type": "text", "text": str(replacement)}]}
                loc = replace(loc, body=body)
        filtered.append(loc)
    return filtered


def filter_records_for_active_branch(node_dir: str, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Project raw message dicts onto the active branch with branch-local context_edits."""
    if not has_session_tree(node_dir):
        return records
    snap = _tree_cache.get_or_load(session_tree_path(node_dir))
    edits = snap.branch_context_edits
    result: list[dict[str, Any]] = []
    for rec in records:
        rid = str(rec.get("id") or "")
        if rid in snap.nodes and rid not in snap.active_path_set:
            continue
        if rid in edits:
            replacement = edits[rid]
            if replacement is None:
                continue
            rec = {**rec, "parts": [{"type": "text", "text": str(replacement)}]}
        result.append(rec)
    return result


def extract_branch_records(memory_path: str, messages_path: str, leaf_id: str | None = None) -> list[dict[str, Any]]:
    """Extract the exact root->leaf_id message records (for atomic session forking)."""
    node_dir = node_memory_dir(memory_path, messages_path)
    all_records = _all_linear_records(node_dir)
    if not has_session_tree(node_dir):
        if leaf_id is None:
            return all_records
        out = []
        for rec in all_records:
            out.append(rec)
            if rec.get("id") == leaf_id:
                return out
        raise KeyError(f"Fork target record not found: {leaf_id}")
    snap = _tree_cache.get_or_load(session_tree_path(node_dir))
    target_leaf = snap.active_leaf_id if leaf_id is None else leaf_id
    if target_leaf is not None and target_leaf not in snap.nodes:
        raise KeyError(f"Fork target node not found: {target_leaf}")
    path_set = frozenset(snap.path_to(target_leaf))
    edits = snap.branch_context_edits
    out = []
    for rec in all_records:
        rid = str(rec.get("id") or "")
        if rid not in path_set:
            continue
        if rid in edits:
            if edits[rid] is None:
                continue
            rec = {**rec, "parts": [{"type": "text", "text": str(edits[rid])}]}
        out.append(rec)
    return out


__all__ = [
    "SESSION_TREE_FILENAME",
    "SESSION_TREE_VERSION",
    "SessionTreeSnapshot",
    "append_message_to_tree_unlocked",
    "clear_session_tree_unlocked",
    "extract_branch_records",
    "filter_locations_for_active_branch",
    "filter_records_for_active_branch",
    "has_session_tree",
    "load_session_tree",
    "record_compaction",
    "record_context_edit",
    "session_tree_path",
    "set_node_label",
    "switch_branch",
]
