"""Origin-session context snapshot and callback context assembly for fresh leader sessions."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from src.agent_groups.contracts import GroupHelpRequest, GroupTaskDispatch, GroupTaskReportRecord
from src.agent_groups.delegation import GroupDelegation
from src.agent_groups.repository import GroupRepository
from src.message_protocol import envelope_text
from src.node_storage.node_config_service import read_node_config_optional
from src.node_storage.node_execution_context import resolve_node_storage_paths
from src.node_storage.node_memory_store import load_recent_node_memory_records
from src.node_storage.node_session_store import DEFAULT_SESSION_ID, SessionNotFound

MAX_ORIGIN_EXCERPT_CHARS = 6000
_TRUNCATION_MARKER = "[... 更早对话已省略 ...]"


@dataclass(frozen=True)
class LeaderCallbackContext:
    """Self-contained context package injected into each fresh leader callback session."""

    origin_context_excerpt: str = ""
    sibling_tasks: list[dict[str, str]] = field(default_factory=list)
    parent_task: dict[str, str] | None = None
    prior_help_requests: list[GroupHelpRequest] = field(default_factory=list)
    prior_reports: list[GroupTaskReportRecord] = field(default_factory=list)


def _read_display_name(graph_dir: Path, node_id: str) -> str:
    cfg_path = graph_dir / node_id / "config.json"
    cfg = read_node_config_optional(str(cfg_path)) if cfg_path.is_file() else {}
    if isinstance(cfg, dict):
        name = str(cfg.get("DisplayName") or "").strip()
        if name:
            return name
    return node_id


def _format_memory_record(record: dict) -> str:
    role = str(record.get("role") or "").strip().lower()
    if str(record.get("context_policy") or "").strip().lower() == "exclude":
        return ""
    if role in {"user", "human"}:
        label = "User"
    elif role in {"assistant", "agent"}:
        label = "Assistant"
    elif role == "voice":
        label = "Voice"
    else:
        return ""
    text = envelope_text(record).strip()
    if not text:
        return ""
    return f"[{label}]\n{text}"


def _fit_recent_entries(entries: list[str], *, max_chars: int) -> str:
    full = "\n\n".join(entries)
    if max_chars <= 0 or len(full) <= max_chars:
        return full
    kept_reversed: list[str] = []
    used = len(_TRUNCATION_MARKER) + 2
    for entry in reversed(entries):
        cost = len(entry) + (2 if kept_reversed else 0)
        if kept_reversed and used + cost > max_chars:
            break
        if not kept_reversed and used + len(entry) > max_chars:
            allowance = max(200, max_chars - used)
            kept_reversed.append(entry[-allowance:])
            break
        kept_reversed.append(entry)
        used += cost
    return "\n\n".join([_TRUNCATION_MARKER, *reversed(kept_reversed)])


def _load_session_records(graph_dir: Path, node_id: str, session_id: str) -> list[dict]:
    cfg_path = graph_dir / node_id / "config.json"
    if not cfg_path.is_file():
        return []
    try:
        paths = resolve_node_storage_paths(str(cfg_path), session_id or DEFAULT_SESSION_ID)
    except SessionNotFound:
        return []
    messages_path = Path(paths["messages_path"])
    memory_path = Path(paths["memory_path"])
    if not messages_path.is_file() and not memory_path.is_file():
        return []
    try:
        return load_recent_node_memory_records(str(memory_path), str(messages_path), limit=None)
    except Exception:
        return []


def capture_origin_leader_context(
    graph_dir: Path,
    leader_id: str,
    leader_session_id: str,
    *,
    max_chars: int = MAX_ORIGIN_EXCERPT_CHARS,
) -> tuple[str, str]:
    """Read-only, lock-free snapshot of the leader's originating session up to dispatch time."""
    records = _load_session_records(graph_dir, leader_id, leader_session_id)
    if not records:
        return "", ""
    latest_id = ""
    entries: list[str] = []
    for record in records:
        record_id = str(record.get("id") or "").strip()
        if record_id:
            latest_id = record_id
        formatted = _format_memory_record(record)
        if formatted:
            entries.append(formatted)
    if not entries:
        return latest_id[:160], ""
    return latest_id[:160], _fit_recent_entries(entries, max_chars=max_chars)


def read_origin_context_up_to(
    graph_dir: Path,
    leader_id: str,
    leader_session_id: str,
    up_to_message_id: str = "",
    *,
    max_chars: int = MAX_ORIGIN_EXCERPT_CHARS,
) -> str:
    """Lock-free fallback reader bounded by the dispatch-time message anchor."""
    records = _load_session_records(graph_dir, leader_id, leader_session_id)
    if not records:
        return ""
    anchor = str(up_to_message_id or "").strip()
    entries: list[str] = []
    for record in records:
        formatted = _format_memory_record(record)
        if formatted:
            entries.append(formatted)
        if anchor and str(record.get("id") or "").strip() == anchor:
            break
    if not entries:
        return ""
    return _fit_recent_entries(entries, max_chars=max_chars)


def resolve_parent_dispatch_id(
    repo: GroupRepository,
    delegation: GroupDelegation,
    leader_id: str,
    leader_session_id: str,
    *,
    active_dispatch_id: str = "",
) -> str:
    """Resolve whether the dispatching leader is currently executing a superior's task."""
    explicit = str(active_dispatch_id or "").strip()
    if explicit:
        parent = repo.get_dispatch_optional(explicit)
        if parent is not None and parent.member_node_id == leader_id:
            return parent.id
    _, parent_groups = repo.node_group_roles(leader_id)
    if not parent_groups:
        return ""
    parent_ids = [group.id for group in parent_groups]
    active_parent = delegation.latest_session_dispatch_across_groups(
        parent_ids,
        leader_id,
        leader_session_id,
        active_only=True,
    )
    return active_parent.id if active_parent is not None else ""


def build_leader_callback_context(
    graph_dir: Path,
    repo: GroupRepository,
    dispatch: GroupTaskDispatch | None,
    *,
    exclude_help_id: str = "",
    exclude_latest_report: bool = False,
    sibling_limit: int = 10,
) -> LeaderCallbackContext:
    """Assemble full task-lineage context for a brand-new leader callback session."""
    if dispatch is None:
        return LeaderCallbackContext()

    origin_excerpt = str(dispatch.origin_context_excerpt or "").strip()
    if not origin_excerpt:
        origin_excerpt = read_origin_context_up_to(
            graph_dir,
            dispatch.leader_node_id,
            dispatch.leader_session_id,
            dispatch.origin_leader_message_id,
        )

    siblings: list[dict[str, str]] = []
    for item in repo.list_dispatches_by_leader_session(
        dispatch.group_id,
        dispatch.leader_session_id,
        limit=sibling_limit + 1,
    ):
        if item.id == dispatch.id:
            continue
        siblings.append({
            "id": item.id,
            "title": item.title,
            "member_id": item.member_node_id,
            "member_name": _read_display_name(graph_dir, item.member_node_id),
            "status": item.status,
        })
        if len(siblings) >= sibling_limit:
            break

    parent_task: dict[str, str] | None = None
    if dispatch.parent_dispatch_id:
        parent = repo.get_dispatch_optional(dispatch.parent_dispatch_id)
        if parent is not None:
            parent_task = {
                "id": parent.id,
                "title": parent.title,
                "leader_node_id": parent.leader_node_id,
                "leader_name": _read_display_name(graph_dir, parent.leader_node_id),
                "status": parent.status,
            }

    prior_help = [req for req in dispatch.help_requests if req.id != exclude_help_id]
    reports = list(dispatch.report_history)
    if exclude_latest_report and reports:
        reports = reports[:-1]

    return LeaderCallbackContext(
        origin_context_excerpt=origin_excerpt,
        sibling_tasks=siblings,
        parent_task=parent_task,
        prior_help_requests=prior_help,
        prior_reports=reports,
    )
