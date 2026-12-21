"""Read-only inspection of group members, Notes, capabilities, sessions, and sanitized configs."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from src.node_storage.graph_config_file import read_graph_config
from src.node_storage.node_config_service import read_node_config_optional
from src.node_storage.node_session_store import SESSION_NODE_TYPES, list_sessions
from src.node_storage.node_state_machine import parse_node_state
from src.web_backend.node_notes import normalize_node_notes

from .repository import GroupRepository

_SENSITIVE_KEY_FRAGMENTS = ("token", "secret", "password", "api_key", "apikey", "cookie", "credential", "private_key")
_EXCLUDED_CONFIG_KEYS = frozenset({
    "pending", "inflight", "completed_requests", "last_completed_request",
    "runtime_tool_calls", "last_runtime_event", "held_outputs", "ui",
    "last_message", "last_output", "node_event_seq", "graph_id", "node_id",
    "DisplayName", "tools", "skills", "mcp_servers", "plugins", "state",
})


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _sanitize_node_config(raw: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key or key.startswith("_") or key in _EXCLUDED_CONFIG_KEYS:
            continue
        lowered = key.lower()
        if any(fragment in lowered for fragment in _SENSITIVE_KEY_FRAGMENTS):
            continue
        if isinstance(value, str) and len(value) > 4000:
            cleaned[key] = value[:4000] + "...(truncated)"
        else:
            cleaned[key] = value
    return cleaned


def _recent_member_sessions(config_path: Path, type_id: str, *, limit: int = 8) -> list[dict[str, str]]:
    if type_id not in SESSION_NODE_TYPES or not config_path.is_file():
        return []
    try:
        rows = list_sessions(str(config_path))
    except Exception:
        return []
    active = [
        row for row in rows
        if isinstance(row, dict)
        and not row.get("archived")
        and not row.get("deleted")
        and not row.get("group_chat_id")
    ]
    active.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
    return [
        {
            "session_id": str(row.get("id") or ""),
            "title": str(row.get("title") or ""),
            "created_at": str(row.get("created_at") or ""),
        }
        for row in active[:limit]
        if str(row.get("id") or "")
    ]


def _read_graph_notes(graph_dir: Path) -> dict[str, str]:
    graph_config_path = graph_dir / "graph.json"
    if not graph_config_path.is_file():
        return {}
    try:
        return normalize_node_notes(read_graph_config(str(graph_config_path)).get("node_notes"))
    except Exception:
        return {}


def _read_display_name(graph_dir: Path, node_id: str) -> str:
    config_path = graph_dir / node_id / "config.json"
    raw_cfg = read_node_config_optional(str(config_path)) if config_path.is_file() else {}
    if isinstance(raw_cfg, dict):
        name = str(raw_cfg.get("DisplayName") or "").strip()
        if name:
            return name
    return node_id


def _inspect_single_group(
    graph_dir: Path,
    repo: GroupRepository,
    group,
    actor_id: str,
    *,
    actor_session_id: str = "default",
    notes: dict[str, str],
    include_subgroups: bool = True,
) -> dict[str, Any]:
    active_counts: dict[str, int] = {}
    for dispatch in repo.list_dispatches(group.id, limit=100):
        if dispatch.status in ("queued", "running"):
            active_counts[dispatch.member_node_id] = active_counts.get(dispatch.member_node_id, 0) + 1
    members_payload: list[dict[str, Any]] = []
    for member in group.members:
        config_path = graph_dir / member.node_id / "config.json"
        raw_cfg = read_node_config_optional(str(config_path)) if config_path.is_file() else {}
        if not isinstance(raw_cfg, dict):
            raw_cfg = {}
        pending = raw_cfg.get("pending")
        type_id = str(raw_cfg.get("type_id") or "")
        entry: dict[str, Any] = {
            "node_id": member.node_id,
            "name": str(raw_cfg.get("DisplayName") or member.node_id),
            "type_id": type_id,
            "is_leader": member.node_id == group.leader_id,
            "is_self": member.node_id == actor_id,
            "note": notes.get(member.node_id, ""),
            "role": member.role,
            "state": parse_node_state(raw_cfg.get("state")),
            "pending_count": len(pending) if isinstance(pending, list) else 0,
            "active_task_count": active_counts.get(member.node_id, 0),
            "supports_sessions": type_id in SESSION_NODE_TYPES,
            "recent_sessions": _recent_member_sessions(config_path, type_id),
            "tools": _string_list(raw_cfg.get("tools")),
            "skills": _string_list(raw_cfg.get("skills")),
            "mcp_servers": _string_list(raw_cfg.get("mcp_servers")),
            "plugins": _string_list(raw_cfg.get("plugins")),
            "config": _sanitize_node_config(raw_cfg),
        }
        if include_subgroups and member.node_id != group.leader_id:
            sub_group = repo.led_group(member.node_id)
            if sub_group is not None:
                sub_members = [
                    {
                        "node_id": sub_member.node_id,
                        "name": _read_display_name(graph_dir, sub_member.node_id),
                        "note": notes.get(sub_member.node_id, ""),
                    }
                    for sub_member in sub_group.members
                    if sub_member.node_id != sub_group.leader_id
                ]
                entry["sub_group"] = {
                    "group_id": sub_group.id,
                    "group_name": sub_group.name,
                    "member_count": len(sub_members),
                    "members": sub_members,
                }
        members_payload.append(entry)
    members_payload.sort(key=lambda item: (not item["is_leader"], item["node_id"]))
    return {
        "group_id": group.id,
        "group_name": group.name,
        "leader_id": group.leader_id,
        "is_leader": group.leader_id == actor_id,
        "is_member": group.leader_id != actor_id,
        "your_node_id": actor_id,
        "your_session_id": actor_session_id or "default",
        "members": members_payload,
    }


def inspect_group_members(
    graph_dir: Path,
    repo: GroupRepository,
    group_id: str,
    actor_id: str,
    *,
    actor_session_id: str = "default",
) -> dict[str, Any]:
    group = repo.get(group_id, actor_id)
    notes = _read_graph_notes(graph_dir)
    return _inspect_single_group(
        graph_dir,
        repo,
        group,
        actor_id,
        actor_session_id=actor_session_id,
        notes=notes,
        include_subgroups=True,
    )


def inspect_node_groups(
    graph_dir: Path,
    repo: GroupRepository,
    actor_id: str,
    *,
    actor_session_id: str = "default",
) -> dict[str, Any]:
    """Inspect a node's group roles, supporting nodes that are both leader and member."""
    from .contracts import GroupNotFound

    led_group, parent_group = repo.node_group_roles(actor_id)
    if led_group is None and parent_group is None:
        raise GroupNotFound("current node does not belong to any collaboration group")
    notes = _read_graph_notes(graph_dir)
    primary = led_group if led_group is not None else parent_group
    snapshot = _inspect_single_group(
        graph_dir,
        repo,
        primary,
        actor_id,
        actor_session_id=actor_session_id,
        notes=notes,
        include_subgroups=True,
    )
    snapshot["is_leader"] = led_group is not None
    snapshot["is_member"] = parent_group is not None
    if led_group is not None and parent_group is not None:
        parent_snap = _inspect_single_group(
            graph_dir,
            repo,
            parent_group,
            actor_id,
            actor_session_id=actor_session_id,
            notes=notes,
            include_subgroups=False,
        )
        leader_name = next(
            (m["name"] for m in parent_snap["members"] if m["node_id"] == parent_snap["leader_id"]),
            parent_snap["leader_id"] or "",
        )
        snapshot["parent_group"] = {
            "group_id": parent_snap["group_id"],
            "group_name": parent_snap["group_name"],
            "leader_id": parent_snap["leader_id"],
            "leader_name": leader_name,
            "members": parent_snap["members"],
        }
    return snapshot
