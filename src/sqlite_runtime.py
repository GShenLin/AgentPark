"""Shared SQLite connection factory with one-time WAL and busy_timeout setup."""
from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

from src.node_storage.secure_fs import ensure_private_dir, harden_new_file, precreate_private_file

_WAL_LOCK = threading.Lock()
_WAL_CONFIGURED: dict[str, tuple[int, int, int]] = {}


def _file_identity(path_str: str) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path_str)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_ctime_ns)


def _needs_wal_setup(resolved: str) -> bool:
    ident = _file_identity(resolved)
    with _WAL_LOCK:
        cached = _WAL_CONFIGURED.get(resolved)
        if cached is not None and ident is not None and cached == ident:
            return False
        return True


def _mark_wal_configured(resolved: str) -> None:
    ident = _file_identity(resolved)
    if ident is None:
        return
    with _WAL_LOCK:
        _WAL_CONFIGURED[resolved] = ident


def connect_sqlite(
    path: str | Path,
    *,
    timeout: float = 30.0,
    wal: bool = True,
    synchronous: str = "NORMAL",
    busy_timeout_ms: int = 5000,
    foreign_keys: bool = False,
    row_factory: Any = None,
    isolation_level: str | None = "",
    uri: bool = False,
    check_same_thread: bool = True,
    read_only: bool = False,
) -> sqlite3.Connection:
    """Open a SQLite connection with consistent WAL, busy_timeout, and pragma defaults."""
    target: str | Path = path
    is_memory = isinstance(path, str) and (path == ":memory:" or path.startswith("file::memory:"))
    if not read_only and not uri and not is_memory:
        target_path = Path(path)
        if target_path.parent:
            ensure_private_dir(target_path.parent)
        precreate_private_file(target_path)
    effective_timeout = max(float(timeout), max(0, int(busy_timeout_ms)) / 1000.0) if busy_timeout_ms > 0 else float(timeout)
    conn = sqlite3.connect(
        target,
        timeout=effective_timeout,
        isolation_level=isolation_level,
        uri=uri,
        check_same_thread=check_same_thread,
    )
    try:
        if row_factory is not None:
            conn.row_factory = row_factory
        if foreign_keys:
            conn.execute("PRAGMA foreign_keys=ON")
        if wal and not read_only and not uri and not is_memory:
            resolved = os.path.normcase(os.path.abspath(os.fspath(path)))
            if _needs_wal_setup(resolved):
                mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()
                if mode and str(mode[0]).lower() == "wal":
                    _mark_wal_configured(resolved)
                if synchronous:
                    conn.execute(f"PRAGMA synchronous={synchronous}")
            for suffix in ("-wal", "-shm", "-journal"):
                sibling = Path(f"{os.fspath(path)}{suffix}")
                if sibling.exists():
                    harden_new_file(sibling)
        return conn
    except BaseException:
        conn.close()
        raise


__all__ = ["connect_sqlite"]
