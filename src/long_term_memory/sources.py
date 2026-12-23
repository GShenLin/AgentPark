from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path

from src.message_protocol import envelope_text
from src.node_storage.node_memory_store import load_recent_node_memory_records
from .contracts import Source, digest


def history_stat_signature(node_dir: Path) -> str:
    """Fast O(files) stat fingerprint of node history files without reading file bodies."""
    entries: list[str] = []
    candidates = [node_dir / "memory.md", node_dir / "messages.jsonl"]
    archive_dir = node_dir / "archive"
    if archive_dir.is_dir():
        try:
            with os.scandir(archive_dir) as it:
                for day in sorted((e for e in it if e.is_dir()), key=lambda e: e.name):
                    candidates.append(Path(day.path) / "memory.md")
                    candidates.append(Path(day.path) / "messages.jsonl")
        except OSError:
            pass
    for path in candidates:
        try:
            st = os.stat(path)
        except OSError:
            continue
        rel = os.path.relpath(path, node_dir).replace("\\", "/")
        entries.append(f"{rel}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}")
    return "|".join(entries)


def load_sources(node_dir: Path) -> list[Source]:
    """Read a transactionally consistent node history, including archived tool evidence."""
    records = load_recent_node_memory_records(
        str(node_dir / "memory.md"), str(node_dir / "messages.jsonl"), limit=None,
        roles={"user", "assistant", "assistant_progress", "tool", "function", "system"},
    )
    groups: dict[str, list[dict]] = {}
    legacy_turn = ""
    for record in records:
        role = record.get("role")
        record_id = record["id"]
        if role == "user":
            legacy_turn = record_id
        trace_id = record.get("trace_id") or legacy_turn
        if not trace_id:
            continue
        groups.setdefault(trace_id, []).append({
            "id": record_id, "role": role, "created_at": record["created_at"],
            "text": envelope_text(record), "parts": record.get("parts", []),
        })
    result = []
    for trace, items in groups.items():
        updated = max(datetime.fromisoformat(item["created_at"].replace("Z", "+00:00")).timestamp() for item in items)
        complete = any(item["role"] == "user" for item in items) and items[-1]["role"] == "assistant"
        result.append(Source(digest(trace), trace, updated, tuple(items), complete))
    return sorted(result, key=lambda source: (source.updated_at, source.id))
