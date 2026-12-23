"""Data model, O(1) adjacency index, and stat-cached reader for append-only tree JSONL sessions."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import json
import os
import threading
from typing import Any

SESSION_TREE_FILENAME = "session_tree.jsonl"
SESSION_TREE_VERSION = 1


@dataclass(frozen=True)
class SessionTreeSnapshot:
    version: int
    nodes: dict[str, dict[str, Any]]
    children_by_parent: dict[str | None, tuple[str, ...]]
    active_leaf_id: str | None
    active_path_ids: tuple[str, ...]
    active_path_set: frozenset[str]
    labels: dict[str, str]
    branch_context_edits: dict[str, str | None]
    active_compaction: dict[str, Any] | None
    branch_summaries: tuple[dict[str, Any], ...]
    leaves: tuple[str, ...]

    def get_children(self, parent_id: str | None) -> tuple[str, ...]:
        """O(1) children lookup (beats Pi's O(N) linear scan of byId)."""
        return self.children_by_parent.get(parent_id, ())

    def path_to(self, leaf_id: str | None) -> tuple[str, ...]:
        if not leaf_id or leaf_id not in self.nodes:
            return ()
        chain: list[str] = []
        seen: set[str] = set()
        cur: str | None = leaf_id
        while cur is not None and cur in self.nodes and cur not in seen:
            seen.add(cur)
            chain.append(cur)
            cur = self.nodes[cur].get("parent_id")
        chain.reverse()
        return tuple(chain)

    def to_view(self) -> dict[str, Any]:
        node_list = []
        for nid, entry in self.nodes.items():
            item = {
                "id": nid,
                "parent_id": entry.get("parent_id"),
                "type": entry.get("type"),
                "role": entry.get("role", ""),
                "trace_id": entry.get("trace_id", ""),
                "created_at": entry.get("created_at", ""),
                "preview": entry.get("preview", ""),
                "on_active_branch": nid in self.active_path_set,
                "children": list(self.get_children(nid)),
            }
            if nid in self.labels:
                item["label"] = self.labels[nid]
            if entry.get("type") == "branch_summary":
                item["from_id"] = entry.get("from_id")
                item["summary"] = entry.get("summary", "")
            elif entry.get("type") == "compaction":
                item["first_kept_id"] = entry.get("first_kept_id")
                item["summary"] = entry.get("summary", "")
            node_list.append(item)
        return {
            "version": self.version,
            "active_leaf_id": self.active_leaf_id,
            "active_path_ids": list(self.active_path_ids),
            "leaves": list(self.leaves),
            "branch_count": len(self.leaves),
            "labels": dict(self.labels),
            "nodes": node_list,
        }


def build_snapshot_from_entries(entries: list[dict[str, Any]]) -> SessionTreeSnapshot:
    nodes: dict[str, dict[str, Any]] = {}
    children_mut: dict[str | None, list[str]] = {}
    labels: dict[str, str] = {}
    context_edit_entries: list[dict[str, Any]] = []
    active_leaf_id: str | None = None

    for entry in entries:
        etype = str(entry.get("type") or "")
        if etype == "header":
            continue
        if etype == "branch_head":
            leaf = entry.get("leaf_id")
            active_leaf_id = leaf if (leaf is None or leaf in nodes) else active_leaf_id
            continue
        if etype == "label":
            tid = str(entry.get("target_id") or "").strip()
            lbl = entry.get("label")
            if tid:
                if isinstance(lbl, str) and lbl.strip():
                    labels[tid] = lbl.strip()
                else:
                    labels.pop(tid, None)
            continue
        if etype == "context_edit":
            context_edit_entries.append(entry)
            continue

        nid = str(entry.get("id") or "").strip()
        if not nid or nid in nodes:
            continue
        parent_id = entry.get("parent_id")
        if parent_id is not None and parent_id not in nodes:
            parent_id = None
        stored = {**entry, "id": nid, "parent_id": parent_id}
        nodes[nid] = stored
        children_mut.setdefault(parent_id, []).append(nid)
        active_leaf_id = nid

    children_by_parent = {k: tuple(v) for k, v in children_mut.items()}

    chain: list[str] = []
    seen: set[str] = set()
    cur = active_leaf_id
    while cur is not None and cur in nodes and cur not in seen:
        seen.add(cur)
        chain.append(cur)
        cur = nodes[cur].get("parent_id")
    chain.reverse()
    active_path_ids = tuple(chain)
    active_path_set = frozenset(active_path_ids)

    branch_edits: dict[str, str | None] = {}
    for ce in context_edit_entries:
        anchor = ce.get("branch_leaf_id")
        tid = str(ce.get("target_id") or "").strip()
        if not tid:
            continue
        if anchor is None or anchor in active_path_set:
            branch_edits[tid] = ce.get("replacement")

    active_compaction: dict[str, Any] | None = None
    branch_summaries: list[dict[str, Any]] = []
    for nid in active_path_ids:
        item = nodes[nid]
        if item.get("type") == "compaction":
            active_compaction = item
        elif item.get("type") == "branch_summary":
            branch_summaries.append(item)

    leaves = tuple(nid for nid in nodes if nid not in children_by_parent)
    return SessionTreeSnapshot(
        version=SESSION_TREE_VERSION,
        nodes=nodes,
        children_by_parent=children_by_parent,
        active_leaf_id=active_leaf_id,
        active_path_ids=active_path_ids,
        active_path_set=active_path_set,
        labels=labels,
        branch_context_edits=branch_edits,
        active_compaction=active_compaction,
        branch_summaries=tuple(branch_summaries),
        leaves=leaves,
    )


class SessionTreeCache:
    def __init__(self, maxsize: int = 128) -> None:
        self._maxsize = maxsize
        self._lock = threading.Lock()
        self._cache: OrderedDict[str, tuple[tuple[int, int, int], SessionTreeSnapshot]] = OrderedDict()

    def get_or_load(self, path: str) -> SessionTreeSnapshot:
        norm = os.path.normcase(os.path.abspath(path))
        st = os.stat(path)
        sig = (st.st_ino, st.st_size, st.st_mtime_ns)
        with self._lock:
            cached = self._cache.get(norm)
            if cached is not None and cached[0] == sig:
                self._cache.move_to_end(norm)
                return cached[1]
        entries: list[dict[str, Any]] = []
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                line = raw.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    entries.append(obj)
        snap = build_snapshot_from_entries(entries)
        with self._lock:
            self._cache[norm] = (sig, snap)
            self._cache.move_to_end(norm)
            while len(self._cache) > self._maxsize:
                self._cache.popitem(last=False)
        return snap

    def invalidate(self, path: str) -> None:
        norm = os.path.normcase(os.path.abspath(path))
        with self._lock:
            self._cache.pop(norm, None)


__all__ = [
    "SESSION_TREE_FILENAME",
    "SESSION_TREE_VERSION",
    "SessionTreeCache",
    "SessionTreeSnapshot",
    "build_snapshot_from_entries",
]
