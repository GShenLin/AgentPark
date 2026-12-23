"""Ownership-verified directory rotation and bounded rolling storage for frame traces."""
from __future__ import annotations

import errno
from datetime import datetime
import json
import os
from pathlib import Path
import re
import stat
from time import perf_counter, sleep
from typing import Any, Callable
from uuid import uuid4

from .frame_trace_format import SCHEMA_VERSION, TRACE_OWNER

_IMAGE_RE = re.compile(r'^f\d{6,}_\d{8,}\.jpg$')
_DECISION_IMAGE_RE = re.compile(r'^d\d{6,}_f\d{6,}_\d{8,}\.jpg$')
_SEGMENT_RE = re.compile(r'^(frames|inputs|decisions)\.\d{4,}\.jsonl$')
_META_TMP_RE = re.compile(r'^meta\.[0-9a-f]{32}\.tmp$')
_REPARSE_ATTR = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x0400)
_WIN_TRANSIENT_REPLACE_ERRORS = frozenset({5, 32})
DEFAULT_REPLACE_TIMEOUT_SEC = 0.12
_REPLACE_BACKOFF_SEC = (0.002, 0.004, 0.008, 0.012, 0.016)


def is_link_or_reparse(path: Path) -> bool:
    """Fail-closed check for symlinks, Windows NTFS junctions, and reparse points."""
    try:
        if path.is_symlink():
            return True
        isjunction = getattr(os.path, 'isjunction', None)
        if isjunction is not None and isjunction(path):
            return True
        st = os.lstat(path)
    except OSError:
        return True
    return bool(getattr(st, 'st_file_attributes', 0) & _REPARSE_ATTR)


def _is_expected_entry(name: str, *, subdir: str | None = None) -> bool:
    if subdir == 'images':
        return bool(_IMAGE_RE.match(name))
    if subdir == 'decision_images':
        return bool(_DECISION_IMAGE_RE.match(name))
    if name in ('meta.json', 'frames.jsonl', 'inputs.jsonl', 'decisions.jsonl', 'images', 'decision_images'):
        return True
    return bool(_SEGMENT_RE.match(name) or _META_TMP_RE.match(name))


def _read_owned_meta(path: Path) -> dict[str, Any] | None:
    if is_link_or_reparse(path):
        return None
    try:
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            return None
        meta_path = path / 'meta.json'
        if is_link_or_reparse(meta_path) or not stat.S_ISREG(os.lstat(meta_path).st_mode):
            return None
        meta = json.loads(meta_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    if meta.get('owner') != TRACE_OWNER or meta.get('schema_version') != SCHEMA_VERSION:
        return None
    return meta


class MetaPublishAbortedError(OSError):
    """Raised when an atomic metadata publish is cancelled by an active abort signal."""

    def __init__(self, message: str = 'Metadata publish aborted.') -> None:
        super().__init__(errno.ECANCELED, message)


def _is_valid_segment_name(name: str) -> bool:
    return name in ('frames.jsonl', 'inputs.jsonl', 'decisions.jsonl') or bool(_SEGMENT_RE.match(name))


def _owned_segment_names(meta: dict[str, Any]) -> set[str] | None:
    files = meta.get('files')
    if not isinstance(files, dict):
        return None
    names: set[str] = set()
    for list_key in ('frames_segments', 'inputs_segments', 'decisions_segments'):
        raw = files.get(list_key)
        if raw is None:
            continue
        if not isinstance(raw, list):
            return None
        for entry in raw:
            if not isinstance(entry, str) or not _is_valid_segment_name(entry):
                return None
            names.add(entry)
    for single_key in ('frames', 'inputs', 'decisions'):
        raw = files.get(single_key)
        if raw is None:
            continue
        if not isinstance(raw, str) or not _is_valid_segment_name(raw):
            return None
        names.add(raw)
    return names


def is_owned_closed_trace_dir(path: Path) -> bool:
    """True only when path is a non-link directory proven to be a finished trace with inactive writer and no foreign files."""
    meta = _read_owned_meta(path)
    if meta is None or meta.get('status') not in ('closed', 'error') or meta.get('writer_active') is not False:
        return False
    owned_segments = _owned_segment_names(meta)
    if owned_segments is None:
        return False
    try:
        for child in path.iterdir():
            if is_link_or_reparse(child) or not _is_expected_entry(child.name):
                return False
            mode = os.lstat(child).st_mode
            if child.name in ('images', 'decision_images'):
                if not stat.S_ISDIR(mode):
                    return False
                for img in child.iterdir():
                    if is_link_or_reparse(img) or not _is_expected_entry(img.name, subdir=child.name):
                        return False
                    if not stat.S_ISREG(os.lstat(img).st_mode):
                        return False
            elif not stat.S_ISREG(mode):
                return False
            elif child.name.endswith('.jsonl') and child.name not in owned_segments:
                return False
    except OSError:
        return False
    return True


def safe_remove_owned_trace_dir(path: Path) -> None:
    """Delete a verified owned finished trace directory without following links or ignoring errors."""
    if not is_owned_closed_trace_dir(path):
        raise OSError(f'Refusing to remove unverified trace directory: {path.name}')
    for subdir_name in ('images', 'decision_images'):
        subdir = path / subdir_name
        if subdir.exists():
            for img in list(subdir.iterdir()):
                if is_link_or_reparse(img):
                    raise OSError(f'Refusing to unlink link inside {subdir_name}: {img.name}')
                img.unlink()
            subdir.rmdir()
    meta_path = path / 'meta.json'
    for child in list(path.iterdir()):
        if child == meta_path:
            continue
        if is_link_or_reparse(child):
            raise OSError(f'Refusing to unlink link inside trace dir: {child.name}')
        child.unlink()
    meta_path.unlink()
    path.rmdir()


def prune_owned_trace_dirs(traces_root: Path, keep_dir: Path, max_dirs: int) -> list[str]:
    """Prune only finished trace dirs owned by this module; never follow links or touch unknown/active dirs."""
    if is_link_or_reparse(traces_root):
        return [f'{traces_root.name}: refusing to prune link or reparse root']
    active_others = 0
    closed_owned: list[tuple[int, str, Path]] = []
    errors: list[str] = []
    for entry in traces_root.iterdir():
        if entry == keep_dir or is_link_or_reparse(entry):
            continue
        meta = _read_owned_meta(entry)
        if meta is None:
            continue
        if meta.get('status') == 'recording' or meta.get('writer_active') is not False:
            active_others += 1
            continue
        if is_owned_closed_trace_dir(entry):
            try:
                mtime_ns = os.lstat(entry).st_mtime_ns
            except OSError as exc:
                errors.append(f'{entry.name}: {type(exc).__name__}: {exc}')
                continue
            closed_owned.append((mtime_ns, entry.name, entry))
    closed_owned.sort(key=lambda item: (item[0], item[1]), reverse=True)
    keep_closed = max(0, max_dirs - 1 - active_others)
    for _, name, stale in closed_owned[keep_closed:]:
        try:
            safe_remove_owned_trace_dir(stale)
        except OSError as exc:
            errors.append(f'{name}: {type(exc).__name__}: {exc}')
    return errors


def allocate_trace_dir(traces_root: Path, label: str) -> Path:
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
    safe = ''.join(ch if (ch.isalnum() or ch in '-_') else '_' for ch in label)[:32] or 'round'
    candidate = traces_root / f'{stamp}_{safe}'
    for suffix in range(1, 100):
        try:
            candidate.mkdir(parents=False, exist_ok=False)
            return candidate
        except FileExistsError:
            candidate = traces_root / f'{stamp}_{safe}_{suffix}'
    raise OSError('Unable to allocate unique frame trace directory.')


def _is_transient_win_replace_error(exc: OSError) -> bool:
    return os.name == 'nt' and getattr(exc, 'winerror', None) in _WIN_TRANSIENT_REPLACE_ERRORS


def _replace_with_bounded_retry(
    src: Path,
    dst: Path,
    *,
    timeout_sec: float = DEFAULT_REPLACE_TIMEOUT_SEC,
    abort: Callable[[], bool] | None = None,
) -> None:
    """Retry atomic os.replace briefly on Windows transient reader sharing conflicts (WinError 5/32)."""
    deadline = perf_counter() + max(0.0, float(timeout_sec))
    attempt = 0
    while True:
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if not _is_transient_win_replace_error(exc) or (abort is not None and abort()):
                raise
            remaining = deadline - perf_counter()
            if remaining <= 0.0:
                raise
            delay = _REPLACE_BACKOFF_SEC[min(attempt, len(_REPLACE_BACKOFF_SEC) - 1)]
            sleep(min(delay, remaining))
            attempt += 1


def write_json_atomic(
    path: Path,
    payload: dict[str, Any],
    *,
    replace_timeout_sec: float = DEFAULT_REPLACE_TIMEOUT_SEC,
    abort: Callable[[], bool] | None = None,
) -> None:
    """Atomically write JSON via temp file + os.replace; explicitly reports persistent & cleanup errors."""
    temp = path.parent / f'{path.stem}.{uuid4().hex}.tmp'
    replaced = False
    primary_exc: OSError | None = None
    try:
        if abort is not None and abort():
            raise MetaPublishAbortedError()
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
        if abort is not None and abort():
            raise MetaPublishAbortedError()
        _replace_with_bounded_retry(temp, path, timeout_sec=replace_timeout_sec, abort=abort)
        replaced = True
    except OSError as exc:
        primary_exc = exc
        raise
    finally:
        if not replaced:
            try:
                temp.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                if primary_exc is None:
                    raise
                base = primary_exc.strerror or str(primary_exc)
                msg = f'{base} (temp cleanup failed: {type(cleanup_exc).__name__}: {cleanup_exc})'
                winerr = getattr(primary_exc, 'winerror', None)
                if primary_exc.errno is None and winerr is None:
                    raise type(primary_exc)(msg) from primary_exc
                raise type(primary_exc)(
                    primary_exc.errno, msg, primary_exc.filename, winerr, getattr(primary_exc, 'filename2', None),
                ) from primary_exc


class RollingJpegStore:
    """Bounded on-disk JPEG ring that evicts oldest routine frames first to keep later combat evidence."""

    def __init__(self, images_dir: Path, *, max_jpegs: int, max_bytes: int, rel_prefix: str = 'images') -> None:
        self.images_dir = images_dir
        self.max_jpegs = max(1, int(max_jpegs))
        self.max_bytes = max(0, int(max_bytes))
        self.rel_prefix = rel_prefix
        self._entries: list[tuple[Path, int, bool]] = []
        self.retained_bytes = 0

    @property
    def retained_count(self) -> int:
        return len(self._entries)

    def discard_last(self) -> str | None:
        """Roll back the most recently saved JPEG if its metadata row failed to persist."""
        if not self._entries:
            return None
        path, size, _ = self._entries[-1]
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            return f'{type(exc).__name__}: {exc}'
        self._entries.pop()
        self.retained_bytes -= size
        return None

    def save(self, img_name: str, data: bytes | None, *, priority: bool) -> dict[str, Any]:
        if not data:
            return {
                'image': None, 'bytes': 0, 'status': 'missing', 'error': None,
                'evicted': 0, 'evicted_bytes': 0, 'evicted_by_count': 0, 'evicted_by_bytes': 0,
            }
        size = len(data)
        if size > self.max_bytes:
            return {
                'image': None, 'bytes': 0, 'status': 'capped_bytes', 'error': None,
                'evicted': 0, 'evicted_bytes': 0, 'evicted_by_count': 0, 'evicted_by_bytes': 0,
            }
        evicted = evicted_bytes = evicted_by_count = evicted_by_bytes = 0
        while self._entries and (len(self._entries) >= self.max_jpegs or self.retained_bytes + size > self.max_bytes):
            by_count = len(self._entries) >= self.max_jpegs
            victim_idx = next((i for i, (_, _, prio) in enumerate(self._entries) if not prio), 0)
            victim_path, victim_size, _ = self._entries[victim_idx]
            try:
                victim_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                return {
                    'image': None, 'bytes': 0, 'status': 'write_error',
                    'error': f'{type(exc).__name__}: {exc}', 'evicted': evicted, 'evicted_bytes': evicted_bytes,
                    'evicted_by_count': evicted_by_count, 'evicted_by_bytes': evicted_by_bytes,
                }
            self._entries.pop(victim_idx)
            self.retained_bytes -= victim_size
            evicted += 1
            evicted_bytes += victim_size
            if by_count:
                evicted_by_count += 1
            else:
                evicted_by_bytes += 1
        target = self.images_dir / img_name
        try:
            target.write_bytes(data)
        except OSError as exc:
            return {
                'image': None, 'bytes': 0, 'status': 'write_error',
                'error': f'{type(exc).__name__}: {exc}', 'evicted': evicted, 'evicted_bytes': evicted_bytes,
                'evicted_by_count': evicted_by_count, 'evicted_by_bytes': evicted_by_bytes,
            }
        self._entries.append((target, size, priority))
        self.retained_bytes += size
        return {
            'image': f'{self.rel_prefix}/{img_name}', 'bytes': size, 'status': 'ok',
            'error': None, 'evicted': evicted, 'evicted_bytes': evicted_bytes,
            'evicted_by_count': evicted_by_count, 'evicted_by_bytes': evicted_by_bytes,
        }


from .frame_trace_jsonl import IndexPublishFailedError, RollingJsonlLog, SegmentRetentionBlockedError

__all__ = [
    'DEFAULT_REPLACE_TIMEOUT_SEC',
    'IndexPublishFailedError',
    'MetaPublishAbortedError',
    'RollingJpegStore',
    'RollingJsonlLog',
    'SegmentRetentionBlockedError',
    'allocate_trace_dir',
    'is_link_or_reparse',
    'is_owned_closed_trace_dir',
    'prune_owned_trace_dirs',
    'safe_remove_owned_trace_dir',
    'write_json_atomic',
]
