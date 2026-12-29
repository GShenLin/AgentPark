"""Shadow Git workspace snapshot and surgical revert engine with TTL GC and mutation gating."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import threading
import time

from src.file_transaction import atomic_write_text, run_with_interprocess_lock
from src.node_storage.secure_fs import ensure_private_dir

DEFAULT_MAX_UNTRACKED_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_SNAPSHOTS = 64
DEFAULT_TTL_SECONDS = 7 * 86400
_GIT_TIMEOUT_SECONDS = 20.0
_SHADOW_GITCONFIG = (
    "[core]\n\tautocrlf = false\n\tlongpaths = true\n\tsymlinks = true\n"
    "\tfsmonitor = false\n\tuntrackedCache = true\n\tsplitIndex = false\n"
    "[feature]\n\tmanyFiles = true\n[index]\n\tversion = 4\n\tthreads = true\n"
)


class ShadowSnapshotError(RuntimeError):
    """Raised when a shadow git snapshot cannot be initialized, captured, or restored."""


@dataclass(frozen=True)
class SnapshotRecord:
    snapshot_id: str
    tree_id: str
    created_at: float
    label: str = ""
    cached: bool = False


def _is_too_broad(worktree: Path, storage_root: Path) -> bool:
    resolved = worktree.resolve()
    if resolved == resolved.parent:
        return True
    try:
        if resolved == Path.home().resolve():
            return True
    except RuntimeError:
        pass
    try:
        storage_root.resolve().relative_to(resolved)
        return True
    except ValueError:
        return False


def _run_git(
    args: Sequence[str], *, env: dict[str, str] | None = None,
    input_bytes: bytes | None = None, timeout: float = _GIT_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[bytes]:
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    try:
        return subprocess.run(
            ["git", "-c", "core.quotepath=false", *args], input=input_bytes,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=full_env, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise ShadowSnapshotError(f"git command failed: {exc}") from exc


def _norm_rel(path: str, worktree: Path) -> str | None:
    raw = str(path or "").strip()
    if not raw:
        return None
    p = Path(raw)
    if p.is_absolute():
        try:
            rel = p.resolve().relative_to(worktree.resolve())
        except ValueError:
            return None
        return rel.as_posix()
    clean = raw.replace("\\", "/").lstrip("./")
    if not clean or clean == ".." or clean.startswith("../") or "/../" in clean:
        return None
    return clean


class ShadowGitSnapshotStore:
    """Zero-pollution shadow git snapshot store for uncommitted worktree capture & surgical undo."""

    def __init__(
        self, worktree: str | Path, storage_root: str | Path, *,
        max_untracked_bytes: int = DEFAULT_MAX_UNTRACKED_BYTES,
        max_snapshots: int = DEFAULT_MAX_SNAPSHOTS, ttl_seconds: float = DEFAULT_TTL_SECONDS,
    ) -> None:
        self.worktree = Path(worktree).resolve()
        self.storage_root = Path(storage_root).resolve()
        if not self.worktree.is_dir():
            raise ShadowSnapshotError(f"Worktree does not exist: {self.worktree}")
        if _is_too_broad(self.worktree, self.storage_root):
            raise ShadowSnapshotError(f"Refusing to snapshot overly broad directory: {self.worktree}")
        key = hashlib.sha256(os.path.normcase(str(self.worktree)).encode("utf-8")).hexdigest()[:16]
        self.git_dir = self.storage_root / "shadow_git" / key
        self.manifest_path = self.git_dir / "agentpark_snapshots.json"
        self.max_untracked_bytes = max(1024, int(max_untracked_bytes))
        self.max_snapshots = max(1, int(max_snapshots))
        self.ttl_seconds = max(60.0, float(ttl_seconds))
        self._lock = threading.Lock()
        self._last_record: SnapshotRecord | None = None
        self._initialized = False

    def _base_args(self) -> list[str]:
        return [f"--git-dir={self.git_dir}", f"--work-tree={self.worktree}"]

    def run_git(self, args: Sequence[str], *, env: dict[str, str] | None = None, input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        self.ensure_initialized()
        return _run_git([*self._base_args(), *args], env=env, input_bytes=input_bytes)

    def invalidate_cache(self) -> None:
        with self._lock:
            self._last_record = None

    def ensure_initialized(self) -> None:
        if self._initialized and (self.git_dir / "HEAD").is_file():
            return
        with self._lock:
            if self._initialized and (self.git_dir / "HEAD").is_file():
                return
            self._init_shadow_repo_unlocked()
            self._initialized = True

    def _init_shadow_repo_unlocked(self) -> None:
        if (self.git_dir / "HEAD").is_file():
            return
        ensure_private_dir(self.git_dir.parent)
        staging = self.git_dir.parent / f"{self.git_dir.name}.init-{os.getpid()}-{secrets.token_hex(4)}"
        try:
            init = _run_git(["init", "--bare", str(staging)])
            if init.returncode != 0:
                raise ShadowSnapshotError(f"git init failed: {init.stderr.decode('utf-8', errors='replace')}")
            (staging / "agentpark.gitconfig").write_text(_SHADOW_GITCONFIG, encoding="utf-8")
            with open(staging / "config", "a", encoding="utf-8") as cfg:
                cfg.write("\n[include]\n\tpath = agentpark.gitconfig\n")
            info_dir = staging / "info"
            info_dir.mkdir(parents=True, exist_ok=True)
            (info_dir / "attributes").write_text("* -text -eol -filter\n", encoding="utf-8", newline="\n")
            self._link_source_git_objects_and_index(staging)
            try:
                os.replace(staging, self.git_dir)
            except OSError:
                if not (self.git_dir / "HEAD").is_file():
                    shutil.move(str(staging), str(self.git_dir))
                else:
                    shutil.rmtree(staging, ignore_errors=True)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    def _link_source_git_objects_and_index(self, staging: Path) -> None:
        common = _run_git(["-C", str(self.worktree), "rev-parse", "--git-common-dir"])
        if common.returncode != 0:
            return
        raw_common = common.stdout.decode("utf-8", errors="replace").strip()
        if not raw_common:
            return
        common_dir = Path(raw_common)
        if not common_dir.is_absolute():
            common_dir = (self.worktree / common_dir).resolve()
        source_objects = common_dir / "objects"
        if source_objects.is_dir():
            alt = staging / "objects" / "info" / "alternates"
            alt.parent.mkdir(parents=True, exist_ok=True)
            alt.write_text(source_objects.as_posix() + "\n", encoding="utf-8", newline="\n")
        git_dir_proc = _run_git(["-C", str(self.worktree), "rev-parse", "--git-dir"])
        raw_git_dir = git_dir_proc.stdout.decode("utf-8", errors="replace").strip() if git_dir_proc.returncode == 0 else ""
        actual_git_dir = Path(raw_git_dir) if raw_git_dir else common_dir
        if not actual_git_dir.is_absolute():
            actual_git_dir = (self.worktree / actual_git_dir).resolve()
        source_index = actual_git_dir / "index"
        if source_index.is_file():
            try:
                shutil.copy2(source_index, staging / "index")
                _run_git([f"--git-dir={staging}", f"--work-tree={self.worktree}", "update-index", "--no-split-index"])
            except OSError:
                pass

    def _make_temp_index(self) -> Path:
        base_index = self.git_dir / "index"
        tmp_index = self.git_dir / f"index.ap-{os.getpid()}-{secrets.token_hex(6)}"
        if base_index.is_file():
            try:
                os.link(base_index, tmp_index)
            except OSError:
                shutil.copy2(base_index, tmp_index)
        return tmp_index

    def _commit_temp_index(self, tmp_index: Path) -> None:
        base_index = self.git_dir / "index"
        if not tmp_index.is_file():
            return
        for attempt in range(3):
            try:
                os.replace(tmp_index, base_index)
                return
            except OSError:
                if attempt == 2:
                    tmp_index.unlink(missing_ok=True)
                    return
                time.sleep(0.02)

    def _collect_paths_to_stage(self, env: dict[str, str], changed_paths: Sequence[str] | None) -> list[str]:
        if changed_paths is not None:
            rels = []
            for p in changed_paths:
                rel = _norm_rel(p, self.worktree)
                if rel and not rel.startswith(".git/"):
                    rels.append(rel)
            return sorted(set(rels))

        base = self._base_args()
        diff = _run_git([*base, "diff-files", "--name-only", "-z"], env=env)
        untracked = _run_git([*base, "ls-files", "--others", "--exclude-standard", "-z"], env=env)
        paths: set[str] = set()
        if diff.returncode == 0 and diff.stdout:
            for item in diff.stdout.split(b"\x00"):
                if item:
                    paths.add(item.decode("utf-8", errors="replace"))
        if untracked.returncode == 0 and untracked.stdout:
            for item in untracked.stdout.split(b"\x00"):
                if not item:
                    continue
                rel = item.decode("utf-8", errors="replace")
                if rel == ".git" or rel.startswith(".git/"):
                    continue
                full = self.worktree / rel.replace("/", os.sep)
                try:
                    if full.is_file() and full.stat().st_size > self.max_untracked_bytes:
                        continue
                except OSError:
                    continue
                paths.add(rel)
        return sorted(paths)

    def _run_locked(self, fn):
        ensure_private_dir(self.git_dir.parent)
        with self._lock:
            return run_with_interprocess_lock(f"{self.git_dir}.lock", fn)

    def capture(
        self, *, mutated: bool = True, changed_paths: Sequence[str] | None = None, label: str = "",
    ) -> SnapshotRecord:
        """Capture worktree tree OID. Clean/read-only calls with mutated=False spawn 0 git processes."""
        if not mutated and self._last_record is not None:
            last = self._last_record
            return SnapshotRecord(last.snapshot_id, last.tree_id, last.created_at, last.label, cached=True)
        return self._run_locked(lambda: self._capture_unlocked(changed_paths=changed_paths, label=label))

    def _capture_unlocked(self, *, changed_paths: Sequence[str] | None = None, label: str = "") -> SnapshotRecord:
        self._init_shadow_repo_unlocked()
        self._initialized = True
        tmp_index = self._make_temp_index()
        env = {"GIT_INDEX_FILE": str(tmp_index)}
        try:
            paths = self._collect_paths_to_stage(env, changed_paths)
            if paths:
                payload = b"\x00".join(p.encode("utf-8") for p in paths) + b"\x00"
                stage = _run_git([*self._base_args(), "update-index", "--add", "--remove", "--replace", "-z", "--stdin"], env=env, input_bytes=payload)
                if stage.returncode != 0:
                    raise ShadowSnapshotError(f"git update-index failed: {stage.stderr.decode('utf-8', errors='replace')}")
            tree_proc = _run_git([*self._base_args(), "write-tree"], env=env)
            if tree_proc.returncode != 0:
                raise ShadowSnapshotError(f"git write-tree failed: {tree_proc.stderr.decode('utf-8', errors='replace')}")
            tree_id = tree_proc.stdout.decode("ascii", errors="replace").strip()
            self._commit_temp_index(tmp_index)
        finally:
            if tmp_index.is_file():
                tmp_index.unlink(missing_ok=True)
        snap_id = f"snap_{secrets.token_hex(6)}"
        now = time.time()
        ref = _run_git([*self._base_args(), "update-ref", f"refs/agentpark/snap/{snap_id}", tree_id])
        if ref.returncode != 0:
            raise ShadowSnapshotError(f"git update-ref failed: {ref.stderr.decode('utf-8', errors='replace')}")
        record = SnapshotRecord(snap_id, tree_id, now, label, cached=False)
        self._record_manifest_unlocked(record)
        self._last_record = record
        return record

    def delete_snapshots(self, snapshot_ids: Sequence[str]) -> None:
        ids = {str(s).strip() for s in snapshot_ids if str(s or "").strip()}
        if not ids or not (self.git_dir / "HEAD").is_file():
            return
        def _delete() -> None:
            for sid in ids:
                _run_git([*self._base_args(), "update-ref", "-d", f"refs/agentpark/snap/{sid}"])
            items = self._load_manifest_unlocked()
            kept = [item for item in items if item.get("snapshot_id") not in ids]
            if len(kept) != len(items):
                atomic_write_text(str(self.manifest_path), json.dumps(kept, ensure_ascii=False) + "\n")
        self._run_locked(_delete)

    def restore(self, tree_id: str, *, paths: Sequence[str] | None = None) -> dict[str, list[str]]:
        """Surgically restore `paths` (or all differing files) to `tree_id`, deleting newer files."""
        return self._run_locked(lambda: self._restore_unlocked(tree_id, paths=paths))

    def _restore_unlocked(self, tree_id: str, *, paths: Sequence[str] | None = None) -> dict[str, list[str]]:
        self._init_shadow_repo_unlocked()
        self._initialized = True
        tmp_index = self._make_temp_index()
        env = {"GIT_INDEX_FILE": str(tmp_index)}
        try:
            base = self._base_args()
            if paths is None:
                dirty = self._collect_paths_to_stage(env, None)
                if dirty:
                    payload = b"\x00".join(p.encode("utf-8") for p in dirty) + b"\x00"
                    upd = _run_git([*base, "update-index", "--add", "--remove", "--replace", "-z", "--stdin"], env=env, input_bytes=payload)
                    if upd.returncode != 0:
                        raise ShadowSnapshotError(f"git update-index failed: {upd.stderr.decode('utf-8', errors='replace')}")
                cur_proc = _run_git([*base, "write-tree"], env=env)
                if cur_proc.returncode != 0:
                    raise ShadowSnapshotError(f"git write-tree failed: {cur_proc.stderr.decode('utf-8', errors='replace')}")
                cur_tree = cur_proc.stdout.decode("ascii", errors="replace").strip()
                diff = _run_git([*base, "diff-tree", "-r", "--name-only", "-z", tree_id, cur_tree])
                if diff.returncode != 0:
                    raise ShadowSnapshotError(f"git diff-tree failed: {diff.stderr.decode('utf-8', errors='replace')}")
                target_paths = [item.decode("utf-8", errors="replace") for item in diff.stdout.split(b"\x00") if item]
            else:
                target_paths = sorted({r for p in paths if (r := _norm_rel(p, self.worktree))})
            if not target_paths:
                return {"restored": [], "deleted": []}
            ls = _run_git([*base, "ls-tree", "-r", "--name-only", "-z", tree_id, "--", *target_paths])
            if ls.returncode != 0:
                raise ShadowSnapshotError(f"git ls-tree failed: {ls.stderr.decode('utf-8', errors='replace')}")
            present_in_tree = {item.decode("utf-8", errors="replace") for item in ls.stdout.split(b"\x00") if item}
            to_restore = [p for p in target_paths if p in present_in_tree]
            to_delete = [p for p in target_paths if p not in present_in_tree]
            if to_restore:
                spec = b"\x00".join(p.encode("utf-8") for p in to_restore) + b"\x00"
                chk = _run_git([*base, "checkout", tree_id, "--pathspec-from-file=-", "--pathspec-file-nul"], env=env, input_bytes=spec)
                if chk.returncode != 0:
                    raise ShadowSnapshotError(f"git checkout restore failed: {chk.stderr.decode('utf-8', errors='replace')}")
            for rel in to_delete:
                full = self.worktree / rel.replace("/", os.sep)
                if full.is_file() or full.is_symlink():
                    full.unlink(missing_ok=True)
                elif full.is_dir():
                    shutil.rmtree(full, ignore_errors=True)
            self._commit_temp_index(tmp_index)
            self._last_record = None
            return {"restored": to_restore, "deleted": to_delete}
        finally:
            if tmp_index.is_file():
                tmp_index.unlink(missing_ok=True)

    def prune_expired(self, *, now: float | None = None, run_gc: bool = True) -> dict[str, int]:
        """Fix OpenCode's unbounded snapshot disk leak: drop expired/excess refs and optionally gc."""
        ts = time.time() if now is None else now
        def _prune() -> dict[str, int]:
            if not (self.git_dir / "HEAD").is_file():
                return {"kept": 0, "pruned": 0}
            items = self._load_manifest_unlocked()
            cutoff = ts - self.ttl_seconds
            kept = [item for item in items if float(item.get("created_at", 0.0)) >= cutoff]
            kept.sort(key=lambda x: float(x.get("created_at", 0.0)), reverse=True)
            kept = kept[:self.max_snapshots]
            kept_ids = {item["snapshot_id"] for item in kept}
            pruned = [item for item in items if item["snapshot_id"] not in kept_ids]
            for item in pruned:
                _run_git([*self._base_args(), "update-ref", "-d", f"refs/agentpark/snap/{item['snapshot_id']}"])
            if pruned:
                atomic_write_text(str(self.manifest_path), json.dumps(kept, ensure_ascii=False) + "\n")
                if run_gc:
                    _run_git([*self._base_args(), "gc", "--prune=now", "--quiet"])
            return {"kept": len(kept), "pruned": len(pruned)}
        return self._run_locked(_prune)

    def _load_manifest_unlocked(self) -> list[dict]:
        if not self.manifest_path.is_file():
            return []
        try:
            data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (OSError, json.JSONDecodeError):
            return []

    def _record_manifest_unlocked(self, record: SnapshotRecord) -> None:
        items = self._load_manifest_unlocked()
        items.append({"snapshot_id": record.snapshot_id, "tree_id": record.tree_id, "created_at": record.created_at, "label": record.label})
        atomic_write_text(str(self.manifest_path), json.dumps(items, ensure_ascii=False) + "\n")


__all__ = [
    "DEFAULT_MAX_SNAPSHOTS", "DEFAULT_MAX_UNTRACKED_BYTES", "DEFAULT_TTL_SECONDS",
    "ShadowGitSnapshotStore", "ShadowSnapshotError", "SnapshotRecord",
]
