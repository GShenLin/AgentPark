"""Session identity, metadata, and routing for work without a session target."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, TypedDict
from uuid import NAMESPACE_URL, uuid4, uuid5

from src.file_transaction import atomic_write_text

from .node_event_sequence import bump_node_event_seq
from .node_memory_errors import NodeMemoryPersistenceError, NodeMemoryPersistenceFailure
from .node_session_cache import (
    cached_unread_session_ids,
    list_cached_additional_sessions,
    list_cached_sessions,
    on_order_written,
    on_session_written,
    read_cached_document,
)
from .runtime_state_memory_store import runtime_state_memory_store


DEFAULT_SESSION_ID = "default"
UNTITLED_SESSION = "新会话"
AUTO_TITLE_LIMIT = 48
SESSION_NODE_TYPES = frozenset({"agent_node", "codex_node", "acp_agent_node"})
SessionCategory = Literal["default", "group"]
GROUP_SESSION_SOURCES = frozenset({
    "group_task", "group_notice", "group_task_feedback", "group_task_help",
})
GROUP_TASK_TITLE_PREFIXES = ("组任务：", "组任务:", "[组长任务指派]")
GROUP_SESSION_TITLE_PREFIXES = (
    *GROUP_TASK_TITLE_PREFIXES,
    "组汇报：", "组汇报:",
    "组求助：", "组求助:",
    "组异常：", "组异常:",
    "[组员任务结果反馈]",
    "[组员中途求助]",
    "[组长协助回复]",
)


def session_category_for_source(source: str | None) -> SessionCategory:
    return "group" if source in GROUP_SESSION_SOURCES else "default"


def session_category(session: dict) -> SessionCategory:
    explicit = session.get("category")
    if explicit in ("default", "group"):
        return explicit
    if session.get("id") != DEFAULT_SESSION_ID:
        title = str(session.get("title") or "").strip()
        if title.startswith(GROUP_SESSION_TITLE_PREFIXES):
            return "group"
    return "default"


def is_group_task_session(session: dict) -> bool:
    if session_category(session) != "group" or "group_chat_id" in session:
        return False
    if "group_task" in session:
        return session["group_task"] is True
    # Existing sessions use the same task markers as the group partition.
    return str(session.get("title") or "").strip().startswith(GROUP_TASK_TITLE_PREFIXES)


def _session_partition(session: dict) -> str:
    if session["archived"]:
        return "archived"
    return session_category(session)


class SessionCompletionCursor(TypedDict):
    generation: str
    sequence: int


class SessionNotFound(ValueError):
    pass


class SessionArchived(ValueError):
    pass


def session_id_for_item(item: dict | None) -> str:
    return (item or {}).get("session_id") or DEFAULT_SESSION_ID


def session_directory(config_path: str, session_id: str = DEFAULT_SESSION_ID) -> Path:
    node_directory = Path(config_path).resolve().parent
    if session_id == DEFAULT_SESSION_ID:
        return node_directory
    if not isinstance(session_id, str) or not re.fullmatch(r"[a-f0-9]{32}", session_id):
        raise SessionNotFound("node session not found")
    path = node_directory / "sessions" / session_id
    if path.resolve() != path:
        raise SessionNotFound("node session not found")
    return path


def _metadata_path(config_path: str, session_id: str) -> Path:
    directory = session_directory(config_path, session_id)
    return directory / "sessions" / "default.json" if session_id == DEFAULT_SESSION_ID else directory / "session.json"


def _read_document(config_path: str, session_id: str) -> dict:
    document = read_cached_document(config_path, session_id)
    if document is None:
        raise SessionNotFound("node session not found")
    return document


def read_session(config_path: str, session_id: str, *, active: bool = False) -> dict:
    document = _read_document(config_path, session_id)
    if document.get("deleted"):
        raise SessionNotFound("node session not found")
    if active and document["archived"]:
        raise SessionArchived("node session is archived")
    return document


def write_session(config_path: str, document: dict) -> dict:
    path = _metadata_path(config_path, document["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(str(path), json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    on_session_written(config_path, document)
    return document


def create_session(config_path: str, title: str | None, *, accepts_implicit: bool = False,
                   session_id: str | None = None, group_chat_id: str | None = None,
                   category: SessionCategory | None = None, group_task: bool | None = None) -> dict:
    document = {
        "id": session_id or uuid4().hex,
        "title": UNTITLED_SESSION if title is None else title,
        "title_source": "pending" if title is None else "manual",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "archived": False,
    }
    if accepts_implicit:
        document["accepts_implicit"] = True
    if group_chat_id is not None:
        document["group_chat_id"] = group_chat_id
    if category is not None:
        document["category"] = category
    if group_task is not None:
        document["group_task"] = group_task
    return write_session(config_path, document)


def unread_completion(session: dict) -> str | None:
    completion_id = session.get("completion_id")
    return completion_id if completion_id != session.get("read_completion_id") else None


def has_unread_session(config_path: str, state: dict | None = None) -> bool:
    """Whether any visible, non-processing session has an unacknowledged completion."""
    unread_ids = cached_unread_session_ids(config_path)
    if not unread_ids:
        return False
    from .node_session_turns import inflight_sessions

    if state is None:
        state = runtime_state_memory_store.snapshot_fields(config_path, {"inflight", "inflight_sessions"})
    turns = inflight_sessions(state)
    return any(session_id not in turns for session_id in unread_ids)


def admit_task_session(config_path: str, title: str, idempotency_key: str,
                       *, group_chat_id: str | None = None,
                       source: str | None = None) -> dict:
    """Called under the queue lock for a new delivery or a replay of a durable task."""
    session_key = f"agentpark:group-chat:{group_chat_id}" if group_chat_id is not None else idempotency_key
    session_id = uuid5(NAMESPACE_URL, session_key).hex if session_key else None
    if session_id:
        document = read_cached_document(config_path, session_id)
        if document is not None:
            if document["archived"]:
                raise SessionArchived("node session is archived")
            return document
    category = session_category_for_source(source)
    # Task notices get a dedicated session. Group chats have their own identity.
    task = source in {"group_task", "group_notice"} and group_chat_id is None
    return create_session(config_path, title, session_id=session_id, group_chat_id=group_chat_id,
                          category=category if category == "group" else None,
                          group_task=task if category == "group" else None)


def record_session_completion(config_path: str, session_id: str) -> SessionCompletionCursor:
    """Advance the receipt only after the turn's result has been persisted."""
    cursor: SessionCompletionCursor

    def record(state):
        nonlocal cursor
        session = read_session(config_path, session_id)
        previous = session.get("completion_cursor")
        cursor = (
            {"generation": previous["generation"], "sequence": previous["sequence"] + 1}
            if previous is not None else {"generation": uuid4().hex, "sequence": 1}
        )
        session["completion_id"] = uuid4().hex
        session["completion_cursor"] = cursor
        try:
            write_session(config_path, session)
        except OSError as exc:
            raise NodeMemoryPersistenceError([
                NodeMemoryPersistenceFailure("session_completion", str(_metadata_path(config_path, session_id)), str(exc)),
            ]) from exc
        bump_node_event_seq(state)

    runtime_state_memory_store.update(config_path, record)
    return cursor


def _title_from_message(message: dict) -> str:
    parts = message.get("parts", [])
    text = " ".join(" ".join(part["text"] for part in parts if part["type"] == "text").split())
    if not text:
        if not any(part["type"] == "resource" for part in parts):
            return ""
        text = "附件消息"
    return text if len(text) <= AUTO_TITLE_LIMIT else text[:AUTO_TITLE_LIMIT - 1].rstrip() + "…"


def _awaits_title(session: dict) -> bool:
    source = session.get("title_source")
    return source == "pending" or (source is None and session["title"] == UNTITLED_SESSION)


def title_session_from_history(config_path: str, session: dict) -> dict:
    """Backfill a pending title from the oldest usable user message under the node lock."""
    if not _awaits_title(session):
        return session
    from .node_memory_paths import MEMORY_FILENAME, MESSAGES_FILENAME, iter_archive_date_dirs
    from .node_memory_records import parse_record_line
    from .node_memory_transaction import run_memory_transaction

    directory = session_directory(config_path, session["id"])

    def first_title():
        directories = [*iter_archive_date_dirs(str(directory), reverse=False), directory]
        for entry in directories:
            path = Path(entry) / MESSAGES_FILENAME
            if not path.is_file():
                continue
            with path.open(encoding="utf-8") as handle:
                for number, line in enumerate(handle, start=1):
                    record = parse_record_line(line, line_number=number)
                    if record and record["role"] in {"user", "human"} and (title := _title_from_message(record)):
                        return title
        return ""

    title = run_memory_transaction(str(directory / MEMORY_FILENAME), str(directory / MESSAGES_FILENAME), first_title)
    return {**session, "title": title, "title_source": "automatic"} if title else session


def name_session_from_input(config_path: str, session: dict, item: dict) -> None:
    """Set the title under the same node lock used to admit messages and rename sessions."""
    message = item.get("payload")
    if (not _awaits_title(session) or item.get("source") != "emit"
            or not isinstance(message, dict) or message.get("role") != "user"):
        return
    if session["id"] == DEFAULT_SESSION_ID or session.get("title_source") is None:
        titled = title_session_from_history(config_path, session)
        if titled is not session:
            write_session(config_path, titled)
            return
    if title := _title_from_message(message):
        write_session(config_path, {**session, "title": title, "title_source": "automatic"})


def list_sessions(config_path: str) -> list[dict]:
    return list_cached_sessions(config_path)


def move_session(config_path: str, session_id: str, anchor_id: str, after: bool) -> None:
    """Apply a relative move to the current on-disk order under the queue lock."""
    rows = list_sessions(config_path)
    by_id = {row["id"]: row for row in rows}
    if session_id not in by_id or anchor_id not in by_id:
        raise SessionNotFound("node session not found")
    if session_id == anchor_id or _session_partition(by_id[session_id]) != _session_partition(by_id[anchor_id]):
        raise ValueError("请选择同一分区内的另一条会话")
    order = [key for key in by_id if key != session_id]
    order.insert(order.index(anchor_id) + int(after), session_id)
    path = session_directory(config_path) / "sessions" / "order.json"
    atomic_write_text(str(path), json.dumps(order) + "\n", encoding="utf-8")
    on_order_written(config_path, order)


def _additional_sessions(config_path: str) -> list[dict]:
    return list_cached_additional_sessions(config_path)


def resolve_implicit_session(config_path: str, *, create: bool = False) -> dict:
    """Keep unaddressed work on an open session after the original is archived."""
    default = _read_document(config_path, DEFAULT_SESSION_ID)
    if not default["archived"] and not default.get("implicit_retired"):
        return default
    for session in _additional_sessions(config_path):
        if session.get("accepts_implicit") is True and not session["archived"]:
            return session
    # Only callers holding the node queue lock may create a successor.
    return create_session(config_path, None, accepts_implicit=True) if create else default


def live_target(core, node_id: str, session_id: str):
    if session_id == DEFAULT_SESSION_ID:
        return core.node_live_outputs, node_id
    return core.session_live_outputs, session_id
