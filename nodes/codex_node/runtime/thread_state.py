from __future__ import annotations

# Persists the selected Codex thread and active turn association for a workflow node.
import json
import os
from typing import Any

from src.file_transaction import atomic_write_text
from src.file_transaction import run_with_interprocess_lock


THREAD_STATE_VERSION = 2
THREAD_STATE_FILENAME = "codex_session.json"


def read_selected_thread_id(path: str) -> str:
    state_path = _state_path(path)
    return run_with_interprocess_lock(
        f"{state_path}.lock",
        lambda: _read_payload_unlocked(state_path)["thread_id"],
    )


def read_active_turn_state(path: str) -> dict[str, str]:
    """Return {'thread_id', 'active_turn_id', 'active_trace_id'} for restart reconciliation."""
    state_path = _state_path(path)
    return run_with_interprocess_lock(
        f"{state_path}.lock",
        lambda: _read_payload_unlocked(state_path),
    )


def write_selected_thread_id(path: str, thread_id: str) -> None:
    state_path = _state_path(path)
    selected_thread_id = str(thread_id or "").strip()

    def write_locked() -> None:
        current = _read_payload_unlocked(state_path)
        if selected_thread_id and current["thread_id"] == selected_thread_id and current["active_turn_id"]:
            _write_payload_unlocked(
                state_path,
                thread_id=selected_thread_id,
                active_turn_id=current["active_turn_id"],
                active_trace_id=current["active_trace_id"],
            )
            return
        _write_payload_unlocked(state_path, thread_id=selected_thread_id)

    run_with_interprocess_lock(f"{state_path}.lock", write_locked)


def write_active_turn_state(path: str, *, thread_id: str, turn_id: str, trace_id: str = "") -> None:
    """Atomically persist the in-flight native Codex turn_id alongside thread_id."""
    state_path = _state_path(path)
    selected_thread_id = str(thread_id or "").strip()
    selected_turn_id = str(turn_id or "").strip()
    selected_trace_id = str(trace_id or "").strip()
    if not selected_thread_id or not selected_turn_id:
        raise ValueError("Codex active turn state requires both thread_id and turn_id.")
    run_with_interprocess_lock(
        f"{state_path}.lock",
        lambda: _write_payload_unlocked(
            state_path,
            thread_id=selected_thread_id,
            active_turn_id=selected_turn_id,
            active_trace_id=selected_trace_id,
        ),
    )


def clear_active_turn_state(path: str, *, expected_turn_id: str = "") -> None:
    """Clear active_turn_id after a turn settles cleanly, preserving thread_id."""
    state_path = _state_path(path)
    expected = str(expected_turn_id or "").strip()

    def clear_locked() -> None:
        current = _read_payload_unlocked(state_path)
        if not current["active_turn_id"]:
            return
        if expected and current["active_turn_id"] != expected:
            return
        _write_payload_unlocked(state_path, thread_id=current["thread_id"])

    run_with_interprocess_lock(f"{state_path}.lock", clear_locked)


def session_runtime_key(graph_id: str, node_id: str, state_path: str) -> str:
    return "|".join(
        (
            str(graph_id or "default").strip() or "default",
            str(node_id or "codex").strip() or "codex",
            os.path.normcase(os.path.abspath(state_path)),
        )
    )


def _read_payload_unlocked(path: str) -> dict[str, str]:
    if not os.path.isfile(path):
        return {"thread_id": "", "active_turn_id": "", "active_trace_id": ""}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Failed to read Codex thread selection {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"Codex thread selection must be a JSON object: {path}")
    version = payload.get("version")
    if version not in {1, THREAD_STATE_VERSION}:
        raise RuntimeError(f"Unsupported Codex thread selection version {version!r}: {path}")
    return {
        "thread_id": str(payload.get("thread_id") or "").strip(),
        "active_turn_id": str(payload.get("active_turn_id") or "").strip(),
        "active_trace_id": str(payload.get("active_trace_id") or "").strip(),
    }


def _write_payload_unlocked(
    path: str,
    *,
    thread_id: str,
    active_turn_id: str = "",
    active_trace_id: str = "",
) -> None:
    payload: dict[str, Any] = {
        "version": THREAD_STATE_VERSION,
        "thread_id": thread_id,
    }
    if active_turn_id:
        payload["active_turn_id"] = active_turn_id
    if active_trace_id:
        payload["active_trace_id"] = active_trace_id
    atomic_write_text(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _state_path(path: str) -> str:
    resolved = os.path.abspath(str(path or "").strip())
    if not resolved:
        raise ValueError("Codex thread selection path is required.")
    return resolved


__all__ = [
    "THREAD_STATE_FILENAME",
    "THREAD_STATE_VERSION",
    "clear_active_turn_state",
    "read_active_turn_state",
    "read_selected_thread_id",
    "session_runtime_key",
    "write_active_turn_state",
    "write_selected_thread_id",
]
