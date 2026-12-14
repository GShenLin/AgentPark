"""Persist node conversation identity independently of runtime configuration."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import uuid

from src.file_transaction import atomic_write_text
from .file_lock import file_lease


_SESSION_STATE_LOCK_TIMEOUT = 2.0


def _read_validated_pointer(root: Path, pointer: Path) -> Path:
    state = json.loads(pointer.read_text(encoding="utf-8"))
    if (not isinstance(state, dict) or type(state.get("schema")) is not int or state["schema"] != 1
            or not isinstance(state.get("directory"), str)
            or re.fullmatch(r"[0-9a-f]{24}|[0-9a-f]{32}", state["directory"]) is None):
        raise ValueError(f"Invalid Harness current session: {pointer}")
    directory = root / state["directory"]
    if not directory.is_dir():
        raise ValueError(f"Harness current session directory is missing: {directory}")
    return directory


def peek_state_directory(root: Path) -> Path | None:
    """Read the existing current-session pointer without creating directories or files."""
    pointer = root / "current-session.json"
    if not pointer.is_file():
        return None
    try:
        return _read_validated_pointer(root, pointer)
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def resolve_state_directory(root: Path, *, previous_binding: list[str]) -> Path:
    """Adopt the exact existing binding once, then always use the saved pointer.

    Existing native state stays in place: OpenClaw derives its native session ID
    from this path. Never choose another historical conversation by recency.
    """
    pointer = root / "current-session.json"
    lock_path = root / ".session-state.lock"
    if pointer.exists():
        with file_lease(lock_path, exclusive=False, timeout=_SESSION_STATE_LOCK_TIMEOUT):
            if pointer.exists():
                return _read_validated_pointer(root, pointer)

    with file_lease(lock_path, exclusive=True, timeout=_SESSION_STATE_LOCK_TIMEOUT):
        if pointer.exists():
            return _read_validated_pointer(root, pointer)

        previous_id = hashlib.sha256(json.dumps(previous_binding, ensure_ascii=False).encode("utf-8")).hexdigest()[:24]
        directory = root / previous_id
        if any(path.is_dir() and re.fullmatch(r"[0-9a-f]{32}", path.name) for path in root.iterdir()):
            raise ValueError(f"Harness current session pointer is missing; restore {pointer} to resume existing state.")
        if not directory.is_dir():
            if any(path.is_dir() and re.fullmatch(r"[0-9a-f]{24}", path.name) for path in root.iterdir()):
                raise ValueError(
                    "Existing Harness conversations do not match the current configuration. "
                    "Restore the previous Provider, Model, working directory and instruction once "
                    "to adopt that conversation before switching models."
                )
            directory = root / uuid.uuid4().hex
            directory.mkdir()
        atomic_write_text(str(pointer), json.dumps({"schema": 1, "directory": directory.name}) + "\n",
                          encoding="utf-8")
        return directory
