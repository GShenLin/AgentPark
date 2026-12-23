"""Bounded rolling NDJSON log with exclusive creation, verified publish-before-delete, and short-write recovery."""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
from typing import Any, Callable


class SegmentRetentionBlockedError(OSError):
    """Raised when all existing segments cannot be unlinked (e.g., reader-locked) at max_segments."""

    def __init__(self, message: str, *, prune_errors: tuple[str, ...] = ()) -> None:
        super().__init__(errno.EBUSY, message)
        self.prune_errors = prune_errors


class IndexPublishFailedError(OSError):
    """Raised when rollover index publication fails or aborts before old segment deletion."""

    def __init__(self, message: str) -> None:
        super().__init__(errno.EIO, message)


def _discard_poisoned_handle(fp: Any) -> None:
    """Close underlying raw descriptor without flushing stale buffered bytes from a failed write."""
    if fp is None:
        return
    buf = getattr(fp, 'buffer', None)
    raw = getattr(buf, 'raw', None) if buf is not None else None
    if raw is not None:
        try:
            raw.close()
        except OSError:
            pass
        return
    try:
        fp.close()
    except OSError:
        pass


class RollingJsonlLog:
    """Append-only NDJSON log with exclusive creation, publish-before-delete, and partial-write recovery."""

    def __init__(
        self,
        trace_dir: Path,
        prefix: str,
        *,
        max_rows_per_segment: int,
        max_segments: int = 2,
        commit_on_write: bool = False,
        is_link_fn: Callable[[Path], bool] | None = None,
        on_segments_changed: Callable[[list[str]], bool] | None = None,
    ) -> None:
        self.trace_dir = trace_dir
        self.prefix = prefix
        self.max_rows = max(1, int(max_rows_per_segment))
        self.max_segments = max(1, int(max_segments))
        self.commit_on_write = bool(commit_on_write)
        self._is_link = is_link_fn or Path.is_symlink
        self._on_segments_changed = on_segments_changed
        self._seq = 1
        self._rows_in_segment = 0
        self._segment_poisoned = False
        first_name = f'{prefix}.jsonl'
        first_path = trace_dir / first_name
        self._fp = self._create_exclusive(first_path, first_name)
        self.segments: list[str] = [first_name]
        self._committed_offset = 0

    @property
    def active_name(self) -> str:
        return self.segments[-1]

    def _active_path(self) -> Path:
        return self.trace_dir / self.active_name

    def _create_exclusive(self, path: Path, name: str):
        if os.path.lexists(path):
            raise FileExistsError(errno.EEXIST, f'Refusing to adopt or follow existing segment path: {name}', str(path))
        return path.open('x', encoding='utf-8', newline='\n')

    def _open_active(self) -> None:
        path = self._active_path()
        if self._is_link(path):
            raise OSError(f'Refusing to follow link segment: {self.active_name}')
        self._fp = path.open('a', encoding='utf-8', newline='\n')
        self._committed_offset = path.stat().st_size

    def _notify_segments(self, segments: list[str]) -> bool:
        if self._on_segments_changed is None:
            return True
        return bool(self._on_segments_changed(list(segments)))

    def _rollback_created_segment(self, fp: Any, path: Path, primary_exc: OSError) -> OSError:
        _discard_poisoned_handle(fp)
        try:
            if not self._is_link(path):
                path.unlink(missing_ok=True)
            return primary_exc
        except OSError as cleanup_exc:
            base = primary_exc.strerror or str(primary_exc)
            msg = f'{base} (new segment cleanup failed: {type(cleanup_exc).__name__}: {cleanup_exc})'
            if isinstance(primary_exc, SegmentRetentionBlockedError):
                return SegmentRetentionBlockedError(msg, prune_errors=primary_exc.prune_errors)
            if isinstance(primary_exc, IndexPublishFailedError):
                return IndexPublishFailedError(msg)
            return OSError(primary_exc.errno, msg)

    def _recover_failed_write(self, good_offset: int, primary_exc: OSError) -> OSError:
        fp, self._fp = self._fp, None
        _discard_poisoned_handle(fp)
        seg_path = self._active_path()
        extra_errors: list[str] = []
        truncated = True
        try:
            if self._is_link(seg_path):
                raise OSError(f'Refusing to truncate link segment: {self.active_name}')
            current_size = seg_path.stat().st_size
            if current_size > good_offset:
                os.truncate(seg_path, good_offset)
        except OSError as exc:
            truncated = False
            self._segment_poisoned = True
            extra_errors.append(f'truncate failed: {type(exc).__name__}: {exc}')
        if truncated:
            self._committed_offset = good_offset
            try:
                self._open_active()
            except OSError as exc:
                extra_errors.append(f'reopen failed: {type(exc).__name__}: {exc}')
        if not extra_errors:
            return primary_exc
        base = primary_exc.strerror or str(primary_exc)
        msg = f'{base} ({"; ".join(extra_errors)})'
        winerr = getattr(primary_exc, 'winerror', None)
        if primary_exc.errno is None and winerr is None:
            return type(primary_exc)(msg)
        return type(primary_exc)(
            primary_exc.errno, msg, primary_exc.filename, winerr, getattr(primary_exc, 'filename2', None),
        )

    def ensure_writable(self) -> tuple[int, list[str]]:
        """Ensure an active writable segment exists, rolling over within max_segments if needed."""
        if self._rows_in_segment >= self.max_rows or self._segment_poisoned:
            return self._rollover()
        if self._fp is None:
            self._open_active()
        return 0, []

    def write_row(self, row: dict[str, Any]) -> tuple[int, list[str]]:
        """Write one JSONL row; roll over within max_segments if full. Returns (evicted_segments, prune_errors)."""
        evicted, prune_errors = self.ensure_writable()
        line = json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n'
        if not self.commit_on_write:
            self._fp.write(line)
            self._rows_in_segment += 1
            return evicted, prune_errors

        expected_bytes = len(line.encode('utf-8'))
        good_offset = self._committed_offset
        try:
            self._fp.write(line)
            self._fp.flush()
            actual_size = self._active_path().stat().st_size
            if actual_size < good_offset + expected_bytes:
                raise OSError(
                    errno.EIO,
                    f'Short write on {self.active_name}: expected >= {good_offset + expected_bytes} bytes, got {actual_size}',
                )
        except OSError as exc:
            recovered_exc = self._recover_failed_write(good_offset, exc)
            raise recovered_exc from exc
        self._committed_offset = actual_size
        self._rows_in_segment += 1
        return evicted, prune_errors

    def _rollover(self) -> tuple[int, list[str]]:
        next_seq = self._seq + 1
        next_name = f'{self.prefix}.{next_seq:04d}.jsonl'
        next_path = self.trace_dir / next_name
        # Exclusively create the new segment BEFORE evicting any published segment.
        new_fp = self._create_exclusive(next_path, next_name)
        try:
            self.close()
        except OSError as exc:
            raise self._rollback_created_segment(new_fp, next_path, exc) from exc

        evicted = 0
        prune_errors: list[str] = []
        idx = 0
        while len(self.segments) >= self.max_segments and idx < len(self.segments):
            stale_name = self.segments[idx]
            stale_path = self.trace_dir / stale_name
            if os.path.lexists(stale_path) and self._is_link(stale_path):
                prune_errors.append(f'{stale_name}: OSError: Refusing to unlink link segment: {stale_name}')
                idx += 1
                continue
            provisional = [s for s in self.segments if s != stale_name]
            if not self._notify_segments(provisional):
                err = IndexPublishFailedError(
                    f'Aborted {self.prefix} rollover: index publish failed before deleting {stale_name}.'
                )
                raise self._rollback_created_segment(new_fp, next_path, err)
            try:
                stale_path.unlink()
            except FileNotFoundError:
                self.segments.pop(idx)
                evicted += 1
            except OSError as exc:
                prune_errors.append(f'{stale_name}: {type(exc).__name__}: {exc}')
                idx += 1
            else:
                self.segments.pop(idx)
                evicted += 1

        if len(self.segments) >= self.max_segments:
            self._notify_segments(self.segments)
            err = SegmentRetentionBlockedError(
                f'Cannot roll {self.prefix} log beyond max_segments={self.max_segments}: all existing segments are locked or non-evictable.',
                prune_errors=tuple(prune_errors),
            )
            raise self._rollback_created_segment(new_fp, next_path, err)

        self._seq = next_seq
        self._fp = new_fp
        self.segments.append(next_name)
        self._rows_in_segment = 0
        self._committed_offset = 0
        self._segment_poisoned = False
        return evicted, prune_errors

    def flush(self) -> None:
        if self._fp is not None:
            self._fp.flush()

    def close(self) -> None:
        fp, self._fp = self._fp, None
        if fp is None:
            return
        try:
            fp.flush()
        except OSError as exc:
            _discard_poisoned_handle(fp)
            if self.commit_on_write:
                try:
                    seg_path = self._active_path()
                    if os.path.lexists(seg_path) and not self._is_link(seg_path) and seg_path.stat().st_size > self._committed_offset:
                        os.truncate(seg_path, self._committed_offset)
                except OSError:
                    pass
            raise exc
        else:
            fp.close()
