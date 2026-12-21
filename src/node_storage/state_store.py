import json
import os
from threading import Lock
from weakref import WeakValueDictionary

from src.file_transaction import append_text, canonical_path_key, run_with_interprocess_lock
from .node_config_store import NodeConfigStore, NodeDeletingError
from .node_output_resources import project_output_resources
from .node_output_hold_store import node_output_hold_store
from .node_mid_turn_inputs import consume_mid_turn_user_inputs as _consume_node_mid_turn_user_inputs
from .rotating_event_log import enqueue_graph_event_jsonl as _enqueue_graph_event_jsonl
from .rotating_event_log import flush_graph_event_logs


_JSONL_LOCKS = WeakValueDictionary()
_JSONL_LOCKS_GUARD = Lock()


def _preview_text(value: object, limit: int = 260) -> str:
    raw = "" if value is None else str(value)
    compact = raw.replace("\r", " ").replace("\n", " ")
    if len(compact) <= limit:
        return compact
    return compact[:limit] + "…"


def _append_jsonl_line(file_path: str, payload: dict) -> None:
    if not file_path:
        return
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    lock_path = file_path + ".lock"
    lock_key = canonical_path_key(lock_path)
    with _JSONL_LOCKS_GUARD:
        local_lock = _JSONL_LOCKS.get(lock_key)
        if local_lock is None:
            local_lock = Lock()
            _JSONL_LOCKS[lock_key] = local_lock
    # Threads wait here instead of competing in the Windows CRT file lock,
    # whose blocking mode retries at one-second intervals. Keep the OS lock
    # for other processes writing the same log.
    with local_lock:
        run_with_interprocess_lock(lock_path, lambda: append_text(file_path, line, encoding="utf-8"))


_NODE_CONFIG_STORE = NodeConfigStore()


def _read_json_dict(file_path: str) -> dict:
    return _NODE_CONFIG_STORE.read(file_path)


def _write_json_dict(file_path: str, data: dict) -> bool:
    return _NODE_CONFIG_STORE.write(file_path, data)


def _patch_node_config_persistent_fields(config_path: str, fields: dict) -> dict:
    return _NODE_CONFIG_STORE.patch_persistent_fields(config_path, fields)


def _update_node_config_state(config_path: str, state: str) -> None:
    _NODE_CONFIG_STORE.update_state(config_path, state)


def _transition_node_config_to_idle(config_path: str) -> None:
    _NODE_CONFIG_STORE.transition_to_idle(config_path)


def _complete_node_config_work_with_held_output(config_path: str, item: dict) -> tuple[str, int]:
    return node_output_hold_store.complete_work(config_path, item)


def _resume_node_config_with_held_outputs(config_path: str) -> list[dict]:
    return node_output_hold_store.resume(config_path)


def _append_node_pending(config_path: str, item: dict, *, new_session_title: str | None = None) -> bool:
    return _NODE_CONFIG_STORE.append_pending(config_path, item, new_session_title=new_session_title)


def _pop_node_pending(config_path: str) -> dict | None:
    return _NODE_CONFIG_STORE.pop_pending(config_path)


def _cancel_node_work(config_path: str) -> dict:
    return _NODE_CONFIG_STORE.cancel_work(config_path)


def _mark_node_delete_requested(config_path: str) -> dict:
    return _NODE_CONFIG_STORE.mark_delete_requested(config_path)


def _is_node_stop_requested(config_path: str) -> bool:
    return _NODE_CONFIG_STORE.is_stop_requested(config_path)


def _finish_node_stop_requested(config_path: str, message: str = "Stopped.") -> bool:
    return _NODE_CONFIG_STORE.finish_stop_requested(config_path, message=message)


def _dequeue_node_pending_to_working(config_path: str, runtime_owner_id: str | None = None, *, parallel_sessions: bool = False) -> dict | None:
    return _NODE_CONFIG_STORE.dequeue_pending_to_working(
        config_path, runtime_owner_id=runtime_owner_id, parallel_sessions=parallel_sessions,
    )


def _finish_node_session_turn(config_path: str, item: dict, *, requeue: bool = False) -> None:
    _NODE_CONFIG_STORE.finish_session_turn(config_path, item, requeue=requeue)


def _set_node_config_last_message(config_path: str, output: str) -> None:
    _NODE_CONFIG_STORE.set_last_message(config_path, output)


def _set_node_config_last_output(
    config_path: str,
    output: str,
    message: object,
) -> None:
    _NODE_CONFIG_STORE.set_last_output(
        config_path,
        output,
        project_output_resources(message),
    )


def _set_node_config_runtime_event(config_path: str, event: dict | None, *, reset_history: bool = False) -> None:
    _NODE_CONFIG_STORE.set_runtime_event(config_path, event, reset_history=reset_history)


def _touch_node_config_last_run_at(config_path: str, run_at: str | None = None) -> None:
    _NODE_CONFIG_STORE.touch_last_run_at(config_path, run_at)


def _set_node_config_inflight(config_path: str, item: dict | None) -> None:
    _NODE_CONFIG_STORE.set_inflight(config_path, item)


def _recover_node_config_inflight(config_path: str) -> bool:
    return _NODE_CONFIG_STORE.recover_inflight_to_pending(config_path)


def _recover_node_config_startup_state(config_path: str) -> dict:
    return _NODE_CONFIG_STORE.recover_startup_runtime_state(config_path)


def _recover_node_config_stale_working(config_path: str, stale_seconds: int = 120) -> dict:
    return _NODE_CONFIG_STORE.recover_stale_working(config_path, stale_seconds=stale_seconds)
