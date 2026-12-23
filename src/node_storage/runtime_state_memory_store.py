from __future__ import annotations

import copy
import os
import threading
import time
from typing import Any, Callable

from .pending_message_store import pending_message_store
from .node_runtime_fields import (
    RUNTIME_PROJECTION_DEFAULTS,
    RUNTIME_STATE_DEFAULTS,
    RUNTIME_STATE_FIELDS,
)


RuntimeMutation = Callable[[dict[str, Any]], None]


class RuntimeStateContractError(ValueError):
    pass


class RuntimeStateMemoryStore:
    """Process-local projection for node runtime fields.

    Waiting messages are persisted separately before queue mutations commit.
    Live execution and diagnostics remain a process-local projection.
    """

    def __init__(self) -> None:
        self._items: dict[str, dict[str, Any]] = {}
        self._versions: dict[str, int] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def _key(self, config_path: str) -> str:
        return os.path.normcase(os.path.abspath(str(config_path or "").strip()))

    def _lock_for(self, key: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            return lock

    def _state(self, key: str) -> dict[str, Any]:
        """Load waiting work once; a previous process cannot retain ownership."""
        if key not in self._items:
            pending = pending_message_store.read(key)
            for item in pending:
                item.pop("_runtime_owner_id", None)
            self._items[key] = {"pending": pending, "pending_count": len(pending)} if pending else {}
            if pending:
                self._touch_version(key)
        return self._items[key]

    def _commit(self, key: str, payload: dict[str, Any]) -> None:
        if payload.get("pending", []) != self._state(key).get("pending", []):
            pending_message_store.write(key, payload.get("pending", []))
        self._items[key] = payload
        self._touch_version(key)

    def snapshot(self, config_path: str, *, include_defaults: bool = True) -> dict[str, Any]:
        key = self._key(config_path)
        lock = self._lock_for(key)
        with lock:
            payload = copy.deepcopy(self._state(key))
        return self._with_defaults(payload) if include_defaults else payload

    def snapshot_fields(self, config_path: str, fields: set[str], *, include_defaults: bool = True) -> dict[str, Any]:
        requested = {str(field or "").strip() for field in fields if str(field or "").strip()}
        unknown = requested - RUNTIME_STATE_FIELDS
        if unknown:
            raise RuntimeStateContractError("unknown runtime state fields: " + ", ".join(sorted(unknown)))
        key = self._key(config_path)
        lock = self._lock_for(key)
        with lock:
            source = self._state(key)
            payload = {
                field: copy.deepcopy(source[field])
                for field in requested
                if field in source
            }
        if include_defaults:
            for field, default in RUNTIME_PROJECTION_DEFAULTS.items():
                if field in requested and field not in payload:
                    payload[field] = copy.deepcopy(default)
        return payload

    def replace_from_payload(self, config_path: str, payload: dict[str, Any]) -> None:
        runtime_payload = {
            key: copy.deepcopy(value)
            for key, value in (payload or {}).items()
            if key in RUNTIME_STATE_FIELDS
        }
        self.replace(config_path, runtime_payload)

    def replace(self, config_path: str, runtime_payload: dict[str, Any]) -> None:
        key = self._key(config_path)
        lock = self._lock_for(key)
        with lock:
            self._commit(key, self._normalize(runtime_payload))

    def update(self, config_path: str, mutate: RuntimeMutation) -> dict[str, Any]:
        key = self._key(config_path)
        lock = self._lock_for(key)
        with lock:
            payload = self._normalize(copy.deepcopy(self._state(key)))
            before = copy.deepcopy(payload)
            mutate(payload)
            payload = self._normalize(payload)
            if payload != before:
                self._commit(key, payload)
            return copy.deepcopy(self._with_defaults(payload))

    def while_quiescent(self, config_paths: list[str], operation: Callable):
        """Hold the same locks as execution claims for a short external import.

        The callback may write persistent storage, but must not reenter runtime
        APIs. A pending/inflight task is never modified by synchronization.
        """
        from contextlib import ExitStack
        keys = sorted({self._key(path) for path in config_paths})
        with ExitStack() as stack:
            for key in keys:
                stack.enter_context(self._lock_for(key))
            for key in keys:
                state = self._state(key)
                if (state.get("state") == "working" or state.get("inflight")
                        or state.get("pending") or state.get("pending_count")
                        or state.get("_delete_requested")):
                    raise ValueError("目标智能体正在执行或有排队任务，请等待完成后重试同步。")
            return operation()

    def update_fields(
        self,
        config_path: str,
        fields: set[str],
        mutate: RuntimeMutation,
    ) -> dict[str, Any]:
        requested = {str(field or "").strip() for field in fields if str(field or "").strip()}
        unknown = requested - RUNTIME_STATE_FIELDS
        if unknown:
            raise RuntimeStateContractError("unknown runtime state fields: " + ", ".join(sorted(unknown)))
        key = self._key(config_path)
        lock = self._lock_for(key)
        with lock:
            source = self._state(key)
            payload = {
                field: copy.deepcopy(source[field])
                for field in requested
                if field in source
            }
            before = copy.deepcopy(payload)
            mutate(payload)
            normalized = self._normalize(payload)
            unexpected = set(normalized) - requested
            if unexpected:
                raise RuntimeStateContractError(
                    "field-scoped runtime mutation produced undeclared fields: "
                    + ", ".join(sorted(unexpected))
                )
            if normalized != before:
                next_state = dict(source)
                for field in requested:
                    next_state.pop(field, None)
                next_state.update(normalized)
                self._commit(key, next_state)
            return copy.deepcopy(normalized)

    def consume_active_session_pending(
        self,
        config_path: str,
        *,
        session_id: str,
        default_session_id: str,
        limit: int,
        match_metadata: Callable[[dict[str, Any]], bool],
        on_consume: Callable[[dict[str, Any]], None],
        on_commit: Callable[[dict[str, Any]], None],
    ) -> list[dict[str, Any]]:
        """Atomically consume matching pending items for an active working session without copying unrelated fields."""
        max_items = max(1, int(limit or 16))
        key = self._key(config_path)
        lock = self._lock_for(key)
        with lock:
            source = self._state(key)
            check = {field: source[field] for field in ("state", "pending", "pending_count") if field in source}
            self._normalize_state(check)
            self._normalize_pending(check)
            self._validate_optional_dict(source, "inflight")
            self._validate_optional_dict(source, "inflight_sessions")
            if "inflight_sessions" in source and any(
                not isinstance(item, dict) for item in source["inflight_sessions"].values()
            ):
                raise RuntimeStateContractError("runtime state field inflight_sessions must map session IDs to objects")
            if bool(source.get("_delete_requested")) or bool(source.get("_stop_requested")):
                return []
            if check.get("state", "idle") not in ("working", "running"):
                return []
            turns = source.get("inflight_sessions")
            if turns:
                session_active = session_id in turns
            else:
                inflight = source.get("inflight")
                active_sid = (inflight.get("session_id") or default_session_id) if isinstance(inflight, dict) else None
                session_active = active_sid == session_id
            if not session_active:
                return []
            pending = source.get("pending")
            if not pending:
                return []
            selected_indices: list[int] = []
            for index, item in enumerate(pending):
                if len(selected_indices) >= max_items:
                    break
                if match_metadata(self._pending_item_metadata(item)):
                    selected_indices.append(index)
            if not selected_indices:
                return []
            selected_set = set(selected_indices)
            consumed = [copy.deepcopy(pending[index]) for index in selected_indices]
            remaining = [copy.deepcopy(item) for index, item in enumerate(pending) if index not in selected_set]
            for item in consumed:
                on_consume(item)
            queue_patch: dict[str, Any] = {"pending": remaining, "pending_count": len(remaining)}
            if "node_event_seq" in source:
                queue_patch["node_event_seq"] = copy.deepcopy(source["node_event_seq"])
            on_commit(queue_patch)
            normalized = self._normalize(queue_patch)
            unexpected = set(normalized) - {"pending", "pending_count", "node_event_seq"}
            if unexpected:
                raise RuntimeStateContractError(
                    "pending consumption produced undeclared fields: " + ", ".join(sorted(unexpected))
                )
            next_state = dict(source)
            next_state.update(normalized)
            self._commit(key, next_state)
            return consumed

    @staticmethod
    def _scalar_or_copy(value: Any) -> Any:
        return value if value is None or isinstance(value, (str, int, float, bool)) else copy.deepcopy(value)

    @classmethod
    def _pending_item_metadata(cls, item: dict[str, Any]) -> dict[str, Any]:
        payload = item.get("payload")
        payload_meta = {"role": cls._scalar_or_copy(payload.get("role"))} if isinstance(payload, dict) else None
        return {
            "source": cls._scalar_or_copy(item.get("source")),
            "delivery": cls._scalar_or_copy(item.get("delivery")),
            "session_id": cls._scalar_or_copy(item.get("session_id")),
            "_access_role": cls._scalar_or_copy(item.get("_access_role")),
            "depth": cls._scalar_or_copy(item.get("depth")),
            "link_id": cls._scalar_or_copy(item.get("link_id")),
            "from": cls._scalar_or_copy(item.get("from")),
            "payload": payload_meta,
        }

    def clear(self, config_path: str) -> None:
        key = self._key(config_path)
        lock = self._lock_for(key)
        with lock:
            if key in self._items:
                self._items.pop(key, None)
                self._touch_version(key)

    def rename(self, old_config_path: str, new_config_path: str) -> None:
        old_key = self._key(old_config_path)
        new_key = self._key(new_config_path)
        if old_key == new_key:
            return
        first, second = sorted((old_key, new_key))
        first_lock = self._lock_for(first)
        second_lock = self._lock_for(second)
        with first_lock:
            with second_lock:
                payload = self._items.pop(old_key, None)
                self._versions.pop(old_key, None)
                if payload is not None:
                    self._items[new_key] = payload
                self._touch_version(new_key)

    def version(self, config_path: str) -> int:
        key = self._key(config_path)
        lock = self._lock_for(key)
        with lock:
            return int(self._versions.get(key) or 0)

    def merge(self, config_path: str, config_payload: dict[str, Any]) -> dict[str, Any]:
        merged = {
            key: copy.deepcopy(value)
            for key, value in (config_payload or {}).items()
            if key not in RUNTIME_STATE_FIELDS
        }
        merged.update(self.snapshot(config_path))
        return merged

    def split_payload(self, payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        config_payload: dict[str, Any] = {}
        runtime_payload: dict[str, Any] = {}
        for key, value in (payload or {}).items():
            if key in RUNTIME_STATE_FIELDS:
                runtime_payload[key] = copy.deepcopy(value)
            else:
                config_payload[key] = copy.deepcopy(value)
        return config_payload, self._normalize(runtime_payload)

    def _normalize(self, payload: dict[str, Any]) -> dict[str, Any]:
        normalized = {
            key: copy.deepcopy(value)
            for key, value in (payload or {}).items()
            if key in RUNTIME_STATE_FIELDS
        }
        self._normalize_state(normalized)
        self._normalize_pending(normalized)
        self._validate_optional_list(normalized, "held_outputs")
        self._validate_optional_dict(normalized, "inflight")
        self._validate_optional_dict(normalized, "inflight_sessions")
        if "inflight_sessions" in normalized and any(
            not isinstance(item, dict) for item in normalized["inflight_sessions"].values()
        ):
            raise RuntimeStateContractError("runtime state field inflight_sessions must map session IDs to objects")
        self._validate_optional_dict(normalized, "last_runtime_event")
        self._validate_optional_list(normalized, "runtime_events")
        self._validate_optional_list(normalized, "runtime_tool_calls")
        self._validate_optional_list(normalized, "provider_request_summaries")
        self._validate_optional_dict(normalized, "provider_request_totals")
        self._validate_optional_list(normalized, "completed_requests")
        self._validate_optional_dict(normalized, "last_completed_request")
        self._validate_output_resources(normalized)
        self._validate_optional_dict(normalized, "goal_state")
        self._validate_optional_non_negative_int(normalized, "node_event_seq")
        return normalized

    def _with_defaults(self, payload: dict[str, Any]) -> dict[str, Any]:
        result = self._normalize(dict(payload))
        for field, default in RUNTIME_STATE_DEFAULTS.items():
            result.setdefault(field, copy.deepcopy(default))
        return result

    def _normalize_state(self, payload: dict[str, Any]) -> None:
        if "state" not in payload:
            return
        value = payload.get("state")
        if not isinstance(value, str) or not value.strip():
            raise RuntimeStateContractError("runtime state field state must be a non-empty string")
        payload["state"] = value.strip().lower()

    def _normalize_pending(self, payload: dict[str, Any]) -> None:
        has_pending = "pending" in payload
        pending = payload.get("pending")
        if has_pending:
            if not isinstance(pending, list):
                raise RuntimeStateContractError("runtime state field pending must be a list")
            for index, item in enumerate(pending):
                if not isinstance(item, dict):
                    raise RuntimeStateContractError(f"runtime state field pending[{index}] must be an object")
            payload["pending"] = list(pending)
            payload["pending_count"] = len(pending)
            return
        if "pending_count" not in payload:
            return
        count = self._require_non_negative_int(payload.get("pending_count"), "pending_count")
        if count != 0:
            raise RuntimeStateContractError("runtime state field pending_count cannot be positive without pending")
        payload["pending_count"] = 0

    def _validate_optional_dict(self, payload: dict[str, Any], key: str) -> None:
        if key in payload and not isinstance(payload.get(key), dict):
            raise RuntimeStateContractError(f"runtime state field {key} must be an object")

    def _validate_optional_list(self, payload: dict[str, Any], key: str) -> None:
        if key in payload and not isinstance(payload.get(key), list):
            raise RuntimeStateContractError(f"runtime state field {key} must be a list")

    def _validate_optional_non_negative_int(self, payload: dict[str, Any], key: str) -> None:
        if key in payload:
            payload[key] = self._require_non_negative_int(payload.get(key), key)

    def _validate_output_resources(self, payload: dict[str, Any]) -> None:
        if "last_output_resources" not in payload:
            return
        resources = payload.get("last_output_resources")
        if not isinstance(resources, list):
            raise RuntimeStateContractError(
                "runtime state field last_output_resources must be a list"
            )
        for index, part in enumerate(resources):
            if not isinstance(part, dict) or part.get("type") != "resource":
                raise RuntimeStateContractError(
                    f"runtime state field last_output_resources[{index}] must be a resource part"
                )
            resource = part.get("resource")
            if not isinstance(resource, dict) or not str(resource.get("uri") or "").strip():
                raise RuntimeStateContractError(
                    f"runtime state field last_output_resources[{index}].resource.uri is required"
                )

    def _require_non_negative_int(self, value: Any, field_name: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise RuntimeStateContractError(f"runtime state field {field_name} must be a non-negative integer")
        return value

    def _touch_version(self, key: str) -> None:
        self._versions[key] = time.time_ns()


runtime_state_memory_store = RuntimeStateMemoryStore()
