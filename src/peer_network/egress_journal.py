"""Durable egress fault history. It stores routing metadata only."""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import sqlite3
import threading

from src.sqlite_runtime import connect_sqlite


@dataclass(frozen=True)
class EgressPriority:
    priority: int = 0
    last_outcome: str | None = None
    last_result_at: str | None = None
    consecutive_failures: int = 0


def _priorities(db) -> dict[str, EgressPriority]:
    # Only explicit success/failure affects ranking. Cancellation, restart and
    # ambiguous delivery must not label a working exit as unavailable.
    groups = {}
    for row in db.execute("""SELECT target_id, outcome, finished_at FROM egress_events
            WHERE target_id IS NOT NULL AND finished_at IS NOT NULL
            AND outcome IN ('completed', 'connection_failed', 'unavailable', 'upstream_overloaded',
                            'timeout_upload', 'timeout_first_byte', 'timeout_stream_idle')
            ORDER BY finished_at DESC, rowid DESC"""):
        groups.setdefault(row["target_id"], []).append(row)
    result = {}
    for peer, events in groups.items():
        failures = 0
        for event in events:
            if event["outcome"] == "completed":
                break
            failures += 1
        latest = events[0]
        result[peer] = EgressPriority(
            priority=1 if latest["outcome"] == "completed" else -1,
            last_outcome=latest["outcome"], last_result_at=latest["finished_at"],
            consecutive_failures=failures,
        )
    return result


class EgressJournal:
    def __init__(self, path):
        self.path = path
        self._priority_lock = threading.Lock()
        with closing(self._connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS egress_events (
                id TEXT PRIMARY KEY, at TEXT NOT NULL, host TEXT NOT NULL, source TEXT NOT NULL,
                trigger TEXT NOT NULL, target_id TEXT, target_name TEXT, outcome TEXT NOT NULL,
                finished_at TEXT
            )""")
            db.execute("UPDATE egress_events SET outcome='interrupted', finished_at=? "
                       "WHERE outcome IN ('pending', 'connecting', 'forwarding')",
                       (datetime.now(timezone.utc).isoformat(),))
            self._priorities = _priorities(db)

    def _connect(self):
        return connect_sqlite(self.path, timeout=3.0, row_factory=sqlite3.Row)

    def start(self, event_id, host, source, trigger):
        with closing(self._connect()) as db, db:
            db.execute("""INSERT INTO egress_events(id, at, host, source, trigger, outcome)
                       VALUES (?, ?, ?, ?, ?, 'pending')""",
                       (event_id, datetime.now(timezone.utc).isoformat(), host, source, trigger))
            db.execute("DELETE FROM egress_events WHERE rowid IN (SELECT rowid FROM egress_events "
                       "ORDER BY rowid DESC LIMIT -1 OFFSET 2000)")

    def target(self, event_id, peer_id, name):
        with closing(self._connect()) as db, db:
            db.execute("UPDATE egress_events SET target_id=?, target_name=?, outcome='connecting' WHERE id=?",
                       (peer_id, name, event_id))

    def forward(self, event_id):
        with closing(self._connect()) as db, db:
            db.execute("UPDATE egress_events SET outcome='forwarding' WHERE id=?", (event_id,))

    def finish(self, event_id, outcome):
        # Serialize terminal updates, but readers use a replaced snapshot and
        # never block the peer event loop on SQLite or on the writer lock.
        with self._priority_lock:
            with closing(self._connect()) as db, db:
                db.execute("UPDATE egress_events SET outcome=?, finished_at=? WHERE id=?",
                           (outcome, datetime.now(timezone.utc).isoformat(), event_id))
                priorities = _priorities(db)
            self._priorities = priorities

    def priorities(self) -> dict[str, EgressPriority]:
        return self._priorities.copy()

    def recent(self):
        with closing(self._connect()) as db:
            return [dict(row) for row in db.execute("SELECT * FROM egress_events ORDER BY rowid DESC LIMIT 100")]
