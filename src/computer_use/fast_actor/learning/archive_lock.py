"""Cross-process archive file locking and failure-preserving cleanup helpers."""
from __future__ import annotations

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import threading
from time import monotonic, sleep

if os.name == 'nt':
    import msvcrt
else:
    import fcntl

_LOCK_RETRY_SEC = 0.001
_LOCK_TIMEOUT_SEC = 30.0
_WIN_LOCK_CONTENTIONS = frozenset({32, 33})
_THREAD_LOCKS = threading.local()


def lock_path_for(journal_path: Path) -> Path:
    return journal_path.with_suffix('.lock')


def raise_with_cleanup_errors(primary: BaseException, cleanup_errors: list[tuple[str, BaseException]]) -> None:
    detail = '; '.join(f'{action}: {type(err).__name__}: {err}' for action, err in cleanup_errors)
    if isinstance(primary, OSError):
        raise OSError(f'{primary}; cleanup failed ({detail})') from primary
    raise RuntimeError(f'{type(primary).__name__}: {primary}; cleanup failed ({detail})') from primary


def raise_with_cleanup_error(primary: BaseException, cleanup_exc: BaseException, action: str) -> None:
    raise_with_cleanup_errors(primary, [(action, cleanup_exc)])


def _is_lock_contention(exc: OSError) -> bool:
    if os.name == 'nt':
        return exc.errno in (errno.EACCES, errno.EDEADLK) or getattr(exc, 'winerror', None) in _WIN_LOCK_CONTENTIONS
    return isinstance(exc, BlockingIOError) or exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK)


def _acquire_os_lock(handle, timeout_sec: float) -> None:
    deadline = monotonic() + timeout_sec
    if os.name == 'nt':
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b'\0')
            handle.flush()
        while True:
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if not _is_lock_contention(exc):
                    raise
                if monotonic() >= deadline:
                    raise TimeoutError('Timed out waiting for impact archive lock.') from exc
                sleep(_LOCK_RETRY_SEC)
    while True:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as exc:
            if not _is_lock_contention(exc):
                raise
            if monotonic() >= deadline:
                raise TimeoutError('Timed out waiting for impact archive lock.') from exc
            sleep(_LOCK_RETRY_SEC)


def _release_os_lock(handle) -> None:
    if os.name == 'nt':
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def archive_file_lock(journal_path: Path, *, create_parent: bool, timeout_sec: float = _LOCK_TIMEOUT_SEC):
    """Reentrant per-thread, exclusive cross-process file lock for one application archive."""
    resolved = journal_path.resolve()
    held: dict[Path, int] = getattr(_THREAD_LOCKS, 'held', None)
    if held is None:
        held = {}
        _THREAD_LOCKS.held = held
    depth = held.get(resolved, 0)
    if depth > 0:
        held[resolved] = depth + 1
        try:
            yield
        finally:
            held[resolved] -= 1
        return

    if create_parent:
        journal_path.parent.mkdir(parents=True, exist_ok=True)
    elif not journal_path.parent.is_dir():
        yield
        return

    lock_file = lock_path_for(journal_path)
    with lock_file.open('a+b') as handle:
        _acquire_os_lock(handle, timeout_sec)
        held[resolved] = 1
        primary: BaseException | None = None
        try:
            yield
        except BaseException as exc:
            primary = exc
            raise
        finally:
            held.pop(resolved, None)
            try:
                _release_os_lock(handle)
            except BaseException as unlock_exc:
                if primary is not None:
                    raise_with_cleanup_error(primary, unlock_exc, 'unlock archive lock')
                raise
