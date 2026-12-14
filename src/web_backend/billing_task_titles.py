from __future__ import annotations

from pathlib import Path

from src.memory_root import get_memories_root
from src.message_protocol import envelope_text

from src.node_storage.node_memory_paths import ARCHIVE_DIRNAME, MESSAGES_FILENAME
from src.node_storage.node_memory_records import read_jsonl_records_for_roles


def read_billing_task_titles(task_ids: set[str], day: str, *, workspace_id: str | None = None) -> dict[str, str]:
    prefix = f"{workspace_id}/agent:" if workspace_id is not None else "agent:"
    pending = {key.removeprefix(prefix): key for key in task_ids if key.startswith(prefix)}
    if not pending:
        return {}
    root = Path(get_memories_root())
    titles = {}
    node_roots = ("*/*", "*/*/sessions/*")
    patterns = (
        *(f"{node}/{MESSAGES_FILENAME}" for node in node_roots),
        *(f"{node}/{ARCHIVE_DIRNAME}/{day}/{MESSAGES_FILENAME}" for node in node_roots),
        *(f"{node}/{ARCHIVE_DIRNAME}/*/{MESSAGES_FILENAME}" for node in node_roots),
    )
    visited = set()
    for pattern in patterns:
        for path in root.glob(pattern):
            if path in visited:
                continue
            visited.add(path)
            try:
                for record in read_jsonl_records_for_roles(str(path), {"user"}):
                    trace = record.get("trace_id")
                    if trace not in pending:
                        continue
                    title = " ".join(envelope_text(record).split())
                    if title:
                        titles[pending.pop(trace)] = title if len(title) <= 120 else title[:119] + "…"
                        if not pending:
                            return titles
            except FileNotFoundError:
                # The conversation may have been removed after listing the directory.
                continue
    return titles
