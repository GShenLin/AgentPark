"""Persistent session summaries, validated against their exact source files.

The JSONL logs remain authoritative. Only sessions whose dependencies changed
are rebuilt; SQLite transactions keep concurrent readers from seeing partial
summaries. No event bodies or tool artifacts are stored in this read model.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from contextlib import closing, contextmanager
from typing import Any

from src.sqlite_runtime import connect_sqlite
from src.workspace_settings import get_workspace_cache_dir


_PROJECTION_VERSION = 3


def _signature(path: str) -> list[int] | None:
    try:
        stat = os.stat(path)
    except FileNotFoundError:
        return None
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


class AuditSources:
    def __init__(self) -> None:
        self.files: dict[str, list[int] | None] = {}

    def capture(self, path: str) -> None:
        if path not in self.files:
            self.files[path] = _signature(path)

    def unchanged(self) -> bool:
        return all(_signature(path) == signature for path, signature in self.files.items())


class TurnAuditIndex:
    def __init__(self, memories_root: str) -> None:
        root_key = hashlib.sha256(os.path.normcase(os.path.realpath(memories_root)).encode("utf-8")).hexdigest()
        directory = os.path.join(get_workspace_cache_dir(), "turn_audit")
        os.makedirs(directory, exist_ok=True)
        self.path = os.path.join(directory, f"{root_key}.sqlite3")
        self._scoped_lock = threading.RLock()
        self._scoped_conn: sqlite3.Connection | None = None
        self._scoped_depth = 0
        with closing(self._connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS sessions (
                runtime_path TEXT PRIMARY KEY,
                projection_version INTEGER NOT NULL,
                sources TEXT NOT NULL,
                summaries TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS messages (
                source_key TEXT PRIMARY KEY,
                projection_version INTEGER NOT NULL,
                sources TEXT NOT NULL,
                summaries TEXT NOT NULL
            )""")

    def __enter__(self) -> "TurnAuditIndex":
        with self._scoped_lock:
            if self._scoped_depth == 0 and self._scoped_conn is None:
                self._scoped_conn = connect_sqlite(self.path, timeout=15.0, check_same_thread=False)
            self._scoped_depth += 1
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        with self._scoped_lock:
            if self._scoped_depth > 0:
                self._scoped_depth -= 1
            if self._scoped_depth == 0:
                self.close()

    def close(self) -> None:
        with self._scoped_lock:
            conn = self._scoped_conn
            self._scoped_conn = None
            self._scoped_depth = 0
        if conn is not None:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        return connect_sqlite(self.path, timeout=15.0)

    @contextmanager
    def _connection(self, *, write: bool = False):
        with self._scoped_lock:
            if self._scoped_conn is not None:
                if write:
                    with self._scoped_conn:
                        yield self._scoped_conn
                else:
                    yield self._scoped_conn
                return
        with closing(self._connect()) as db:
            if write:
                with db:
                    yield db
            else:
                yield db

    def load(self, runtime_path: str) -> list[dict[str, Any]] | None:
        payload = self._load("sessions", "runtime_path", runtime_path)
        if payload is None:
            return None
        summaries = json.loads(payload)
        if not isinstance(summaries, list) or any(not isinstance(item, dict) for item in summaries):
            raise ValueError("audit session summaries must be an array of objects")
        return summaries

    def load_messages(self, directory: str, dates: list[str]) -> dict[str, dict[str, str]] | None:
        payload = self._load("messages", "source_key", json.dumps([directory, dates]))
        if payload is None:
            return None
        summaries = json.loads(payload)
        if not isinstance(summaries, dict) or any(
            not isinstance(item, dict) or any(not isinstance(text, str) for text in item.values())
            for item in summaries.values()
        ):
            raise ValueError("audit message summaries must map trace IDs to text fields")
        return summaries

    def _load(self, table: str, key_column: str, source_key: str) -> str | None:
        with self._connection(write=False) as db:
            row = db.execute(
                f"SELECT projection_version, sources, summaries FROM {table} WHERE {key_column} = ?",
                (source_key,),
            ).fetchone()
        if row is None or row[0] != _PROJECTION_VERSION:
            return None
        sources = AuditSources()
        sources.files = json.loads(row[1])
        if not sources.unchanged():
            return None
        return row[2]

    def store(self, runtime_path: str, sources: AuditSources, summaries: list[dict[str, Any]]) -> None:
        self._store("sessions", runtime_path, sources, json.dumps(summaries, ensure_ascii=False))

    def store_messages(
        self, directory: str, dates: list[str], sources: AuditSources, summaries: dict[str, dict[str, str]],
    ) -> None:
        self._store("messages", json.dumps([directory, dates]), sources, json.dumps(summaries, ensure_ascii=False))

    def _store(self, table: str, source_key: str, sources: AuditSources, summaries: str) -> None:
        # A writer may append/rotate a log while it is being projected. Return
        # this request's result, but do not persist a mixed source snapshot.
        if not sources.unchanged():
            return
        with self._connection(write=True) as db:
            db.execute(
                f"INSERT OR REPLACE INTO {table} VALUES (?, ?, ?, ?)",
                (source_key, _PROJECTION_VERSION, json.dumps(sources.files), summaries),
            )
