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


def _resolve_active_parent_group(
    repo: GroupRepository,
    parent_groups: list,
    actor_id: str,
    *,
    actor_session_id: str = "default",
    active_dispatch_id: str = "",
):
    if not parent_groups:
        return None
    parent_by_id = {group.id: group for group in parent_groups}
    if active_dispatch_id:
        with repo.connect() as db:
            row = db.execute("SELECT group_id FROM group_dispatches WHERE id=?", (active_dispatch_id,)).fetchone()
        if row is not None and row[0] in parent_by_id:
            return parent_by_id[row[0]]
    session = str(actor_session_id or "").strip()
    if session and len(parent_groups) > 1:
        placeholders = ",".join("?" for _ in parent_groups)
        with repo.connect() as db:
            row = db.execute(
                f"""SELECT group_id FROM group_dispatches
                    WHERE group_id IN ({placeholders}) AND member_node_id=? AND member_session_id=?
                    ORDER BY CASE WHEN status IN ('running','queued') THEN 0 ELSE 1 END, created_at DESC LIMIT 1""",
                (*parent_by_id.keys(), actor_id, session),
            ).fetchone()
        if row is not None and row[0] in parent_by_id:
            return parent_by_id[row[0]]
    return parent_groups[0]


def inspect_node_groups(
    graph_dir: Path,
    repo: GroupRepository,
    actor_id: str,
    *,
    actor_session_id: str = "default",
    active_dispatch_id: str = "",
) -> dict[str, Any]:
    """Inspect a node's group roles, supporting both leading a group and joining multiple groups."""
    from .contracts import GroupNotFound

    led_group, parent_groups = repo.node_group_roles(actor_id)
    if led_group is None and not parent_groups:
        raise GroupNotFound("current node does not belong to any collaboration group")
    notes = _read_graph_notes(graph_dir)
    active_parent = _resolve_active_parent_group(
        repo,
        parent_groups,
        actor_id,
        actor_session_id=actor_session_id,
        active_dispatch_id=active_dispatch_id,
    )
    primary = led_group if led_group is not None else active_parent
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
    snapshot["is_member"] = bool(parent_groups)
    if parent_groups:
        parent_entries: list[dict[str, Any]] = []
        active_parent_entry: dict[str, Any] | None = None
        for parent_group in parent_groups:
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
            entry = {
                "group_id": parent_snap["group_id"],
                "group_name": parent_snap["group_name"],
                "leader_id": parent_snap["leader_id"],
                "leader_name": leader_name,
                "members": parent_snap["members"],
            }
            parent_entries.append(entry)
            if active_parent is not None and parent_group.id == active_parent.id:
                active_parent_entry = entry
        snapshot["parent_groups"] = parent_entries
        if led_group is not None and active_parent_entry is not None:
            snapshot["parent_group"] = active_parent_entry
    return snapshot
