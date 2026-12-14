"""Recover a committed node merge before any normal memory reader/writer."""
from __future__ import annotations

import json
from pathlib import Path

from src.file_transaction import atomic_write_text, run_with_interprocess_lock
from .memory_hooks import notify_memory_invalidated

JOURNAL = ".sync-commit.json"


def _read_json(path: Path, default=None):
    if not path.exists():
        return default
    return run_with_interprocess_lock(
        str(path) + ".json.lock",
        lambda: json.loads(path.read_text(encoding="utf-8")) if path.exists() else default,
    )


def _write_json(path: Path, value) -> None:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    run_with_interprocess_lock(
        str(path) + ".json.lock",
        lambda: atomic_write_text(str(path), text),
    )


def recover(directory: Path):
    journal = directory / JOURNAL
    if not journal.exists():
        return
    changes = _read_json(journal)
    for relative, text in changes.items():
        path = (directory / relative).resolve()
        if not path.is_relative_to(directory.resolve()):
            raise ValueError("invalid sync journal path")
        atomic_write_text(str(path), text)
    # Derived state must also be invalidated when recovering after a crash.
    from src.conversation_context.checkpoint import clear_checkpoint
    from .node_memory_active_state import save_active_memory_state, state_from_records
    from .node_memory_records import read_jsonl_records
    active = str(directory / "messages.jsonl")
    save_active_memory_state(active, state_from_records(read_jsonl_records(active), active))
    notify_memory_invalidated(str(directory), reset=False)
    clear_checkpoint(str(directory))
    journal.unlink()


def commit(directory: Path, changes: dict[str, str]):
    _write_json(directory / JOURNAL, changes)
    recover(directory)
