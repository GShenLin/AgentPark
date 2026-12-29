"""Turn-level file checkpointing and conflict-aware restore backed by Shadow Git."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Any

from src.file_transaction import run_with_interprocess_lock
from src.node_storage.secure_fs import ensure_private_dir, open_private_file
from src.runtime_events.workspace_changes import resolve_local_working_path

from .shadow_snapshot import ShadowGitSnapshotStore, ShadowSnapshotError, _is_too_broad, _run_git
from .turn_checkpoint_restore import (
    ChangeType,
    CheckpointConflict,
    CheckpointDiffEntry,
    CheckpointPreviewResult,
    CheckpointRestoreResult,
    RawTreeDiff,
    diff_tree_entries,
    evaluate_diff_entry,
    normalize_filter_path,
    restore_entry_checked,
)

CHECKPOINT_INDEX_FILENAME = "turn_checkpoints.jsonl"
LOGGER = logging.getLogger(__name__)


class CheckpointNotFoundError(LookupError):
    """Raised when a requested turn checkpoint ID does not exist."""


@dataclass(frozen=True)
class BeforeTurnSnapshot:
    worktree: str
    storage_root: str
    trace_id: str
    session_id: str
    before_snapshot_id: str
    before_tree: str
    captured_at: float


@dataclass(frozen=True)
class TurnCheckpointRecord:
    checkpoint_id: str
    trace_id: str
    session_id: str
    worktree: str
    storage_root: str
    before_tree: str
    after_tree: str
    before_snapshot_id: str
    after_snapshot_id: str
    changed_paths: tuple[str, ...]
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "checkpoint_id": self.checkpoint_id,
            "trace_id": self.trace_id,
            "session_id": self.session_id,
            "worktree": self.worktree,
            "storage_root": self.storage_root,
            "before_tree": self.before_tree,
            "after_tree": self.after_tree,
            "before_snapshot_id": self.before_snapshot_id,
            "after_snapshot_id": self.after_snapshot_id,
            "changed_paths": list(self.changed_paths),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TurnCheckpointRecord:
        return cls(
            checkpoint_id=str(data["checkpoint_id"]),
            trace_id=str(data.get("trace_id") or ""),
            session_id=str(data.get("session_id") or ""),
            worktree=str(data["worktree"]),
            storage_root=str(data["storage_root"]),
            before_tree=str(data["before_tree"]),
            after_tree=str(data["after_tree"]),
            before_snapshot_id=str(data.get("before_snapshot_id") or ""),
            after_snapshot_id=str(data.get("after_snapshot_id") or ""),
            changed_paths=tuple(str(p) for p in (data.get("changed_paths") or ())),
            created_at=float(data.get("created_at") or 0.0),
        )


def _resolve_git_worktree(worktree: str | Path) -> Path | None:
    candidate = Path(worktree)
    if not candidate.is_dir():
        return None
    probe = _run_git(["-C", str(candidate), "rev-parse", "--is-inside-work-tree", "--show-toplevel"])
    if probe.returncode != 0:
        return None
    lines = [line.strip() for line in probe.stdout.decode("utf-8", errors="replace").splitlines() if line.strip()]
    if len(lines) < 2 or lines[0].lower() != "true":
        return None
    top = Path(lines[1]).resolve()
    return top if top.is_dir() else None


class TurnFileCheckpointService:
    """Turn-scoped file checkpoint capture, JSONL indexing, preview, and conflict-aware restore."""

    def __init__(self, storage_dir: str | Path, *, shadow_root: str | Path | None = None) -> None:
        self.storage_dir = Path(storage_dir).resolve()
        self.shadow_root = Path(shadow_root).resolve() if shadow_root is not None else (self.storage_dir / "shadow_snapshots")
        self.index_path = self.storage_dir / CHECKPOINT_INDEX_FILENAME
        self.last_skip_reason: str = ""
        self._lock = threading.Lock()
        self._stores: dict[str, ShadowGitSnapshotStore] = {}

    def _get_store(self, worktree: Path, storage_root: Path | None = None) -> ShadowGitSnapshotStore:
        root = storage_root or self.shadow_root
        key = f"{os.path.normcase(str(worktree))}|{os.path.normcase(str(root))}"
        with self._lock:
            store = self._stores.get(key)
            if store is None:
                store = ShadowGitSnapshotStore(worktree, root)
                self._stores[key] = store
            return store

    def capture_before_turn(
        self, worktree: str | Path, *, trace_id: str, session_id: str = "",
    ) -> BeforeTurnSnapshot | None:
        self.last_skip_reason = ""
        resolved = _resolve_git_worktree(worktree)
        if resolved is None:
            self.last_skip_reason = "not_a_git_worktree"
            return None
        if _is_too_broad(resolved, self.shadow_root):
            self.last_skip_reason = "worktree_too_broad"
            return None
        try:
            store = self._get_store(resolved)
            snap = store.capture(mutated=True, label=f"before:{trace_id}")
        except ShadowSnapshotError as exc:
            self.last_skip_reason = f"snapshot_error:{exc}"
            return None
        return BeforeTurnSnapshot(
            worktree=str(resolved), storage_root=str(self.shadow_root), trace_id=str(trace_id),
            session_id=str(session_id), before_snapshot_id=snap.snapshot_id,
            before_tree=snap.tree_id, captured_at=snap.created_at,
        )

    def capture_after_turn(
        self,
        worktree: str | Path,
        before_record: BeforeTurnSnapshot | None,
        *,
        trace_id: str,
        session_id: str = "",
        mutated: bool = True,
        changed_paths: Sequence[str] | None = None,
    ) -> TurnCheckpointRecord | None:
        self.last_skip_reason = ""
        if before_record is None:
            self.last_skip_reason = "missing_before_snapshot"
            return None
        if not mutated:
            self.last_skip_reason = "not_mutated"
            return None
        resolved = _resolve_git_worktree(worktree)
        if resolved is None:
            self.last_skip_reason = "not_a_git_worktree"
            return None
        if os.path.normcase(str(resolved)) != os.path.normcase(before_record.worktree):
            self.last_skip_reason = "worktree_mismatch"
            return None
        store = self._get_store(resolved, Path(before_record.storage_root))
        after_snap = store.capture(mutated=True, changed_paths=changed_paths, label=f"after:{trace_id}")
        if after_snap.tree_id == before_record.before_tree:
            store.delete_snapshots((before_record.before_snapshot_id, after_snap.snapshot_id))
            self.last_skip_reason = "no_changes"
            return None
        diffs = diff_tree_entries(store, before_record.before_tree, after_snap.tree_id)
        if not diffs:
            store.delete_snapshots((before_record.before_snapshot_id, after_snap.snapshot_id))
            self.last_skip_reason = "no_changes"
            return None
        record = TurnCheckpointRecord(
            checkpoint_id=f"chk_{secrets.token_hex(6)}",
            trace_id=str(trace_id or before_record.trace_id),
            session_id=str(session_id or before_record.session_id),
            worktree=before_record.worktree,
            storage_root=before_record.storage_root,
            before_tree=before_record.before_tree,
            after_tree=after_snap.tree_id,
            before_snapshot_id=before_record.before_snapshot_id,
            after_snapshot_id=after_snap.snapshot_id,
            changed_paths=tuple(item.path for item in diffs),
            created_at=time.time(),
        )
        self._append_record(record)
        store.prune_expired(run_gc=False)
        return record

    def _append_record(self, record: TurnCheckpointRecord) -> None:
        ensure_private_dir(self.storage_dir)
        line = json.dumps(record.to_dict(), ensure_ascii=False) + "\n"

        def _write() -> None:
            with open_private_file(self.index_path, "a", encoding="utf-8") as handle:
                handle.write(line)

        with self._lock:
            run_with_interprocess_lock(f"{self.index_path}.lock", _write)

    def _load_records(self) -> list[TurnCheckpointRecord]:
        if not self.index_path.is_file():
            return []

        def _read() -> list[TurnCheckpointRecord]:
            records: list[TurnCheckpointRecord] = []
            with open_private_file(self.index_path, "r", encoding="utf-8") as handle:
                for line_no, raw in enumerate(handle, 1):
                    text = raw.strip()
                    if not text:
                        continue
                    try:
                        data = json.loads(text)
                    except json.JSONDecodeError:
                        LOGGER.warning("Skipping corrupted checkpoint line %d in %s", line_no, self.index_path)
                        continue
                    if isinstance(data, dict) and data.get("checkpoint_id"):
                        records.append(TurnCheckpointRecord.from_dict(data))
            return records

        with self._lock:
            return run_with_interprocess_lock(f"{self.index_path}.lock", _read)

    def list_checkpoints(
        self, *, session_id: str | None = None, trace_id: str | None = None, limit: int = 50,
    ) -> list[TurnCheckpointRecord]:
        items = self._load_records()
        if session_id:
            items = [item for item in items if item.session_id == session_id]
        if trace_id:
            items = [item for item in items if item.trace_id == trace_id]
        items.reverse()
        return items[: max(1, int(limit))]

    def get_checkpoint(self, checkpoint_id: str) -> TurnCheckpointRecord | None:
        for item in reversed(self._load_records()):
            if item.checkpoint_id == checkpoint_id:
                return item
        return None

    def find_by_trace_id(self, trace_id: str) -> TurnCheckpointRecord | None:
        for item in reversed(self._load_records()):
            if item.trace_id == trace_id:
                return item
        return None

    def _resolve_record(self, checkpoint: TurnCheckpointRecord | str) -> TurnCheckpointRecord:
        if isinstance(checkpoint, TurnCheckpointRecord):
            return checkpoint
        found = self.get_checkpoint(str(checkpoint))
        if found is None:
            raise CheckpointNotFoundError(f"Turn checkpoint not found: {checkpoint}")
        return found

    def _select_diffs(
        self, record: TurnCheckpointRecord, paths: Sequence[str] | None,
    ) -> tuple[ShadowGitSnapshotStore, Path, list[RawTreeDiff], list[str]]:
        worktree = Path(record.worktree).resolve()
        store = self._get_store(worktree, Path(record.storage_root))
        all_diffs = diff_tree_entries(store, record.before_tree, record.after_tree)
        if paths is None:
            return store, worktree, all_diffs, []
        diff_map = {item.path: item for item in all_diffs}
        selected: list[RawTreeDiff] = []
        skipped: list[str] = []
        seen: set[str] = set()
        for raw in paths:
            norm = normalize_filter_path(raw, worktree)
            if norm is None:
                skipped.append(str(raw))
                continue
            if norm in seen:
                continue
            seen.add(norm)
            if norm in diff_map:
                selected.append(diff_map[norm])
            else:
                skipped.append(norm)
        return store, worktree, selected, skipped

    def preview_restore(
        self, checkpoint: TurnCheckpointRecord | str, *, paths: Sequence[str] | None = None,
    ) -> CheckpointPreviewResult:
        record = self._resolve_record(checkpoint)
        _, worktree, diffs, _ = self._select_diffs(record, paths)
        entries: list[CheckpointDiffEntry] = []
        conflicts: list[CheckpointConflict] = []
        for diff in diffs:
            entry, _ = evaluate_diff_entry(worktree, diff)
            entries.append(entry)
            if entry.conflict:
                conflicts.append(CheckpointConflict(entry.path, entry.change_type, entry.conflict_reason))
        return CheckpointPreviewResult(record.checkpoint_id, record.trace_id, tuple(entries), tuple(conflicts))

    def restore_checked(
        self, checkpoint: TurnCheckpointRecord | str, *, paths: Sequence[str] | None = None,
    ) -> CheckpointRestoreResult:
        record = self._resolve_record(checkpoint)
        store, worktree, diffs, skipped = self._select_diffs(record, paths)
        restored: list[str] = []
        deleted: list[str] = []
        conflicts: list[CheckpointConflict] = []
        for diff in diffs:
            entry, insp = evaluate_diff_entry(worktree, diff)
            if entry.conflict:
                conflicts.append(CheckpointConflict(entry.path, entry.change_type, entry.conflict_reason))
                continue
            restore_err = restore_entry_checked(store, worktree, diff, insp)
            if restore_err:
                conflicts.append(CheckpointConflict(diff.path, diff.change_type, restore_err))
            else:
                restored.append(diff.path)
                if diff.change_type == "added":
                    deleted.append(diff.path)
        if restored:
            store.invalidate_cache()
        return CheckpointRestoreResult(restored=restored, conflicts=conflicts, skipped=skipped, deleted=deleted)


def capture_turn_checkpoint_before(st: Any) -> BeforeTurnSnapshot | None:
    if not st.config_path or st.safe_graph_id.lower() == "companion":
        return None
    working_path = resolve_local_working_path(st.context, st.cfg)
    if not working_path:
        return None
    service = TurnFileCheckpointService(Path(st.config_path).parent)
    before = service.capture_before_turn(working_path, trace_id=st.trace_id, session_id=st.session_id)
    if before is not None:
        st.context["_turn_file_checkpoint_before"] = before
    return before


def finalize_turn_checkpoint_after(st: Any, output_message: dict[str, Any]) -> TurnCheckpointRecord | None:
    before = st.context.pop("_turn_file_checkpoint_before", None)
    if not isinstance(before, BeforeTurnSnapshot) or not st.config_path:
        return None
    service = TurnFileCheckpointService(Path(st.config_path).parent)
    try:
        record = service.capture_after_turn(
            before.worktree, before, trace_id=st.trace_id, session_id=st.session_id, mutated=True,
        )
    except ShadowSnapshotError as exc:
        st.context["_turn_file_checkpoint_error"] = str(exc)
        return None
    if record is not None:
        output_message["checkpoint_id"] = record.checkpoint_id
        st.context["turn_checkpoint_id"] = record.checkpoint_id
    return record


__all__ = [
    "BeforeTurnSnapshot",
    "CHECKPOINT_INDEX_FILENAME",
    "ChangeType",
    "CheckpointConflict",
    "CheckpointDiffEntry",
    "CheckpointNotFoundError",
    "CheckpointPreviewResult",
    "CheckpointRestoreResult",
    "TurnCheckpointRecord",
    "TurnFileCheckpointService",
    "capture_turn_checkpoint_before",
    "finalize_turn_checkpoint_after",
]
