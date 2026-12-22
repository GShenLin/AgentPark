from __future__ import annotations

import copy
import json
import os
import re
from datetime import datetime
from typing import Any

from src.file_transaction import atomic_write_text
from src.node_storage.node_session_turns import inflight_sessions


RESTART_RECOVERY_SCHEMA_VERSION = 1
RESTART_RECOVERY_KIND = "agentpark_restart_checkpoint"
RESTART_TAG_KIND = "agentpark_restart_tag"
RESTORED_RUNTIME_FIELDS = (
    "node_event_seq",
    "last_message",
    "last_output_resources",
    "last_run_at",
    "last_runtime_event",
    "runtime_events",
    "runtime_tool_calls",
    "provider_request_summaries",
    "provider_request_totals",
    "completed_requests",
    "last_completed_request",
    "goal",
    "goal_state",
    "held_outputs",
)
_MODEL_STATE_FIELDS = (
    "state",
    "inflight_at",
    "last_message",
    "last_run_at",
    "last_runtime_event",
    "goal",
    "goal_state",
    "pending_count",
)


class RestartRecoveryError(RuntimeError):
    pass


def build_restart_checkpoint(
    *,
    restart_id: str,
    graph_id: str,
    node_id: str,
    type_id: str,
    config_path: str,
    graphs_dir: str,
    runtime_state: dict[str, Any],
) -> dict[str, Any]:
    snapshot = copy.deepcopy(runtime_state)
    inflight = snapshot.get("inflight")
    previous_recovery = None
    if isinstance(inflight, dict):
        inflight.pop("_runtime_owner_id", None)
        previous_recovery = inflight.pop("_restart_recovery", None)
    for turn in (snapshot.get("inflight_sessions") or {}).values():
        turn.pop("_runtime_owner_id", None)
        turn.pop("_restart_recovery", None)
    for item in snapshot.get("pending") or []:
        if isinstance(item, dict):
            item.pop("_runtime_owner_id", None)
    return {
        "schema_version": RESTART_RECOVERY_SCHEMA_VERSION,
        "kind": RESTART_RECOVERY_KIND,
        "restart_id": restart_id,
        "graph_id": graph_id,
        "node_id": node_id,
        "node_type_id": type_id,
        "created_at": datetime.now().astimezone().isoformat(timespec="microseconds"),
        "config_relative_path": os.path.relpath(config_path, graphs_dir).replace("\\", "/"),
        "previous_restart_id": str((previous_recovery or {}).get("restart_id") or ""),
        "runtime_state": snapshot,
    }


def build_restart_model_state(checkpoint: dict[str, Any], session_id: str | None = None) -> dict[str, Any]:
    snapshot = checkpoint["runtime_state"]
    inflight = inflight_sessions(snapshot).get(session_id, {}) if session_id is not None else snapshot.get("inflight", {})
    runtime = {field: copy.deepcopy(snapshot[field]) for field in _MODEL_STATE_FIELDS if field in snapshot}
    return {
        "restart_id": str(checkpoint["restart_id"]),
        "checkpoint_created_at": str(checkpoint["created_at"]),
        "graph_id": str(checkpoint["graph_id"]),
        "node_id": str(checkpoint["node_id"]),
        "node_type_id": str(checkpoint["node_type_id"]),
        "interrupted_task": {
            key: copy.deepcopy(inflight[key])
            for key in ("trace_id", "request_id", "source", "depth", "from")
            if key in inflight
        },
        "runtime_state": runtime,
    }


def validate_restart_checkpoint(checkpoint: dict[str, Any], tag: dict[str, Any]) -> None:
    if checkpoint.get("schema_version") != RESTART_RECOVERY_SCHEMA_VERSION:
        raise RestartRecoveryError("unsupported restart checkpoint schema")
    if checkpoint.get("kind") != RESTART_RECOVERY_KIND:
        raise RestartRecoveryError("invalid restart checkpoint kind")
    for field in ("restart_id", "graph_id", "node_id"):
        if str(checkpoint.get(field) or "") != str(tag.get(field) or ""):
            raise RestartRecoveryError(f"restart checkpoint {field} does not match tag")
    snapshot = checkpoint.get("runtime_state")
    if not isinstance(snapshot, dict) or not inflight_sessions(snapshot):
        raise RestartRecoveryError("restart checkpoint has no recoverable inflight item")


def resolve_inside(root: str, relative: str, label: str) -> str:
    root_path = os.path.realpath(root)
    target = os.path.realpath(os.path.join(root_path, relative))
    try:
        common = os.path.commonpath([os.path.normcase(root_path), os.path.normcase(target)])
    except ValueError as exc:
        raise RestartRecoveryError(f"{label} escapes its root") from exc
    if common != os.path.normcase(root_path):
        raise RestartRecoveryError(f"{label} escapes its root")
    return target


def filename_component(value: object) -> str:
    text = str(value or "").strip()
    safe = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", text).rstrip(". ").strip()
    if not safe:
        raise RestartRecoveryError("restart tag identity component is empty")
    return safe


def read_json_object(path: str, *, required: bool) -> dict[str, Any]:
    if not os.path.isfile(path):
        if required:
            raise RestartRecoveryError(f"restart recovery file not found: {path}")
        return {}
    with open(path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise RestartRecoveryError(f"restart recovery file must contain an object: {path}")
    return payload


def write_json_object(path: str, payload: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def validate_json_payload(payload: dict[str, Any]) -> None:
    json.dumps(payload, ensure_ascii=False, sort_keys=True)


def remove_file_if_exists(path: str) -> None:
    if path and os.path.isfile(path):
        os.remove(path)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="microseconds")


def build_needs_verification_record(
    *,
    restart_id: str,
    graph_id: str,
    node_id: str,
    session_id: str,
    tag: dict[str, Any],
    checkpoint: dict[str, Any],
    reason: str,
    evidence: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "schema_version": RESTART_RECOVERY_SCHEMA_VERSION,
        "kind": "agentpark_restart_needs_verification",
        "restart_id": restart_id,
        "graph_id": graph_id,
        "node_id": node_id,
        "session_id": session_id,
        "node_type_id": str(tag.get("node_type_id") or ""),
        "status": "needs_verification",
        "verification_reason": str(reason or "").strip(),
        "verification_evidence": dict(evidence or {}),
        "marked_at": now_iso(),
        "tag_snapshot": dict(tag),
        "checkpoint_snapshot": checkpoint,
    }


def require_tag_identity(tag: dict[str, Any], graph_id: str, node_id: str, tag_path: str) -> None:
    expected_name = f"{filename_component(graph_id)}_{filename_component(node_id)}.json"
    if os.path.basename(tag_path) != expected_name:
        raise RestartRecoveryError(f"restart tag filename does not match identity: {tag_path}")
    if str(tag.get("graph_id") or "") != graph_id or str(tag.get("node_id") or "") != node_id:
        raise RestartRecoveryError(f"restart tag filename collision: {tag_path}")


def validate_restart_tag(tag: dict[str, Any], tag_path: str) -> None:
    if tag.get("schema_version") != RESTART_RECOVERY_SCHEMA_VERSION or tag.get("kind") != RESTART_TAG_KIND:
        raise RestartRecoveryError(f"invalid restart tag contract: {tag_path}")
    graph_id = str(tag.get("graph_id") or "").strip()
    node_id = str(tag.get("node_id") or "").strip()
    restart_id = str(tag.get("restart_id") or "").strip()
    if not graph_id or not node_id or not restart_id:
        raise RestartRecoveryError(f"restart tag identity is incomplete: {tag_path}")
    if tag.get("status") not in {"pending", "claimed", "completed", "needs_verification"}:
        raise RestartRecoveryError(f"restart tag status is invalid: {tag_path}")
    require_tag_identity(tag, graph_id, node_id, tag_path)


__all__ = [
    "RESTART_RECOVERY_SCHEMA_VERSION",
    "RESTART_TAG_KIND",
    "RESTORED_RUNTIME_FIELDS",
    "RestartRecoveryError",
    "build_needs_verification_record",
    "build_restart_checkpoint",
    "build_restart_model_state",
    "filename_component",
    "now_iso",
    "read_json_object",
    "remove_file_if_exists",
    "require_tag_identity",
    "resolve_inside",
    "validate_json_payload",
    "validate_restart_checkpoint",
    "validate_restart_tag",
    "write_json_object",
]
