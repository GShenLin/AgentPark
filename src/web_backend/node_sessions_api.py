"""Conversation history for visible nodes and owner-only session controls."""
import os
import re
from typing import Annotated, Literal

from fastapi import Body, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from src.harness.memory_reset import clear_harness_memory
from src.harness.process_manager import HarnessProcesses

from src.node_storage.node_execution_context import resolve_node_storage_paths
from .node_live_payload import build_live_output_payload
from .node_knowledge_deposit import NodeKnowledgeDeposit
from .node_session_copy import copy_session
from src.node_storage.session_snapshot import SessionMessageNotFound
from .node_session_deletion import SessionMessageSelection, SessionTurnSelection, delete_session_records
from src.node_storage.node_event_sequence import bump_node_event_seq
from src.node_storage.node_memory_store import clear_conversation_history
from src.node_storage.node_session_drafts import DraftConflict, DraftSnapshot, SessionDraftStore, publish_draft_change
from src.node_storage.node_session_turns import inflight_sessions, session_state
from src.node_storage.node_session_receipts import acknowledge_completion, acknowledge_group_tasks
from src.node_storage.node_session_store import (
    DEFAULT_SESSION_ID, SESSION_NODE_TYPES, SessionArchived, SessionNotFound, create_session,
    is_group_task_session, list_sessions, live_target, move_session, read_session, session_category, session_directory,
    session_id_for_item, title_session_from_history, unread_completion, write_session,
)
from .request_access import has_owner_access
from src.peer_network.principal import PeerPrincipal
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from .service_host import HostBoundService
from .shared import _read_json_dict
from src.node_storage.state_store import NodeDeletingError


class SessionMove(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    anchor_id: str
    position: Literal["before", "after"]


class ArchivedSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    session_ids: list[str] = Field(min_length=1)


HexId = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


class GroupTaskReads(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    completions: dict[HexId, HexId] = Field(min_length=1)


class SessionDeposit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    library_id: str = Field(min_length=1)


class SessionCopyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    up_to_message_id: str | None = Field(default=None, min_length=1)


def _title(value: object) -> str:
    if not isinstance(value, str) or not 0 < len(value.strip()) <= 120:
        raise HTTPException(422, "session title must contain 1 to 120 characters")
    return value.strip()


def _session(path: str, session_id: str) -> dict:
    try:
        return read_session(path, session_id)
    except SessionNotFound as exc:
        raise HTTPException(404, str(exc)) from exc


def _active_turn(state: dict, session_id: str) -> str:
    return str(inflight_sessions(state).get(session_id, {}).get("trace_id") or "")


def _session_view(document: dict, processing: bool) -> dict:
    return {**{key: document[key] for key in ("id", "title", "created_at", "archived")},
            "category": session_category(document),
            "group_task": is_group_task_session(document),
            "title_source": document.get("title_source"), "processing": processing,
            "unread_completion_id": unread_completion(document),
            "read_completion_cursor": document.get("read_completion_cursor")}


class NodeSessionsApi(HostBoundService):
    def _sessions_changed(self, graph, node, config_path: str | None = None, *, read_cursors=None):
        payload = {"event": "node_sessions_changed", "node_instance_id": node}
        if read_cursors:
            payload["read_completion_cursors"] = read_cursors
        if config_path:
            payload["node_runtime"] = self.graph_runtime._node_runtime_event_payload(node, config_path)
        self.core.graph_events.publish(graph, payload)

    def _session_context(self, node_id: str, graph_id: str, request: Request, *, viewing=False):
        if not has_owner_access(request):
            state = request.state
            if not viewing or not (getattr(state, "workspace_account", None)
                                   or isinstance(getattr(state, "peer_principal", None), PeerPrincipal)):
                raise HTTPException(403, "node sessions require owner access")
        graph = self.graph_runtime._sanitize_graph_id(graph_id)
        node = self.graph_runtime._resolve_existing_node_id(graph, node_id)
        if viewing:
            self.core.node_ops.require_node_visible(node, graph, request)
        path = self.graph_runtime._node_config_path(node, graph)
        if not path or not os.path.isfile(path):
            raise HTTPException(404, "node instance not found")
        config = _read_json_dict(path)
        if config.get("type_id") not in SESSION_NODE_TYPES:
            raise HTTPException(422, "this node type does not support sessions")
        if config.get("_delete_requested"):
            raise HTTPException(409, "node is being deleted")
        return graph, node, path

    def list_node_sessions(self, node_id: str, graph_id: str = "", request: Request = None):
        _, _, path = self._session_context(node_id, graph_id, request, viewing=True)
        sessions = []

        def load(state):
            documents = list_sessions(path)
            turns = inflight_sessions(state)
            for document in documents:
                if document["id"] == DEFAULT_SESSION_ID:
                    titled = title_session_from_history(path, document)
                    if titled is not document:
                        document = write_session(path, titled)
                sessions.append(_session_view(document, document["id"] in turns))

        runtime_state_memory_store.update(path, load)
        return {"sessions": sessions}

    def create_node_session(self, node_id: str, payload: dict, graph_id: str = "", request: Request = None):
        graph, node, path = self._session_context(node_id, graph_id, request)
        session = create_session(path, _title(payload["title"]) if "title" in payload else None, category="default")
        self._sessions_changed(graph, node)
        return _session_view(session, False)

    def copy_node_session(self, node_id: str, session_id: str,
                          payload: SessionCopyRequest | None = Body(default=None),
                          graph_id: str = "", request: Request = None):
        from src.harness.acp_sessions import AcpSessionUnsupportedError

        graph, node, path = self._session_context(node_id, graph_id, request)
        up_to_message_id = None
        if payload is not None and payload.up_to_message_id is not None:
            up_to_message_id = payload.up_to_message_id.strip()
            if not up_to_message_id:
                raise HTTPException(422, "up_to_message_id must not be blank")
        config = _read_json_dict(path)
        result = {}

        def copy(state):
            if state.get("_delete_requested") or not os.path.isfile(path):
                raise HTTPException(409, "智能体正在删除，无法复制会话")
            source = _session(path, session_id)
            if session_id in inflight_sessions(state):
                raise HTTPException(409, "请等当前会话处理结束后再分支" if up_to_message_id else "请等当前会话处理结束后再复制")
            result.update(copy_session(path, source, config, up_to_message_id=up_to_message_id))

        try:
            runtime_state_memory_store.update(path, copy)
        except SessionMessageNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except AcpSessionUnsupportedError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (RuntimeError, OSError, ValueError) as exc:
            raise HTTPException(500, f"{'分支' if up_to_message_id else '复制'}会话失败：{exc}") from exc
        self._sessions_changed(graph, node)
        return _session_view(result, False)

    def get_node_session_draft(self, node_id: str, session_id: str, graph_id: str = "", request: Request = None):
        _, _, path = self._session_context(node_id, graph_id, request)
        try:
            return SessionDraftStore(path, session_id).read(active=False)
        except SessionNotFound as exc:
            raise HTTPException(404, str(exc)) from exc

    def save_node_session_draft(self, node_id: str, session_id: str, payload: DraftSnapshot,
                                graph_id: str = "", request: Request = None):
        graph, node, path = self._session_context(node_id, graph_id, request)
        try:
            snapshot = SessionDraftStore(path, session_id).save(payload)
        except SessionNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except (SessionArchived, DraftConflict, NodeDeletingError) as exc:
            raise HTTPException(409, str(exc)) from exc
        if snapshot.revision != payload.revision:
            publish_draft_change(self.core, graph, node, session_id, snapshot.revision)
        return snapshot

    def update_node_session(self, node_id: str, session_id: str, payload: dict,
                            graph_id: str = "", request: Request = None):
        graph, node, path = self._session_context(node_id, graph_id, request)
        if not payload or set(payload) - {"title", "archived"}:
            raise HTTPException(422, "provide a title or archive state")
        result = {}

        def mutate(state):
            nonlocal result
            document = _session(path, session_id)
            if "title" in payload:
                document["category"] = session_category(document)
                if document["category"] == "group":
                    document["group_task"] = is_group_task_session(document)
                document["title"] = _title(payload["title"])
                document["title_source"] = "manual"
            if "archived" in payload:
                archived = payload["archived"]
                if type(archived) is not bool:
                    raise HTTPException(422, "archived must be a boolean")
                if archived and (
                    session_id in inflight_sessions(state)
                    or any(session_id_for_item(item) == session_id for item in state.get("pending", []))
                ):
                    raise HTTPException(409, "wait for or cancel this session's queued and running work")
                document["archived"] = archived
                if archived and session_id == DEFAULT_SESSION_ID:
                    document["implicit_retired"] = True
            if session_id == DEFAULT_SESSION_ID:
                document = title_session_from_history(path, document)
            result = _session_view(write_session(path, document), session_id in inflight_sessions(state))

        runtime_state_memory_store.update(path, mutate)
        if payload.get("archived") is True and result.get("archived") is True:
            if HarnessProcesses._instance is not None:
                HarnessProcesses._instance.forget(session_directory(path, session_id))
        self._sessions_changed(graph, node)
        return result

    def move_node_session(self, node_id: str, session_id: str, payload: SessionMove,
                          graph_id: str = "", request: Request = None):
        graph, node, path = self._session_context(node_id, graph_id, request)
        try:
            runtime_state_memory_store.update(path, lambda _: move_session(
                path, session_id, payload.anchor_id, payload.position == "after"))
        except SessionNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        self._sessions_changed(graph, node)
        return {"ok": True}

    def clear_archived_node_sessions(self, node_id: str, payload: ArchivedSelection,
                                     graph_id: str = "", request: Request = None):
        graph, node, path = self._session_context(node_id, graph_id, request)
        config = _read_json_dict(path)
        ids = set(payload.session_ids)

        def clear(state):
            selected = [row for row in list_sessions(path) if row["id"] in ids]
            occupied = set(inflight_sessions(state)) | {session_id_for_item(i) for i in state.get("pending", [])}
            if any(not row["archived"] or row["id"] in occupied for row in selected):
                raise HTTPException(409, "会话已恢复或有待处理任务，请刷新列表")
            cleared_unread = False
            for row in selected:
                key = row["id"]
                if unread_completion(row):
                    cleared_unread = True
                directory = session_directory(path, key)
                clear_harness_memory(str(directory), config, include_subsessions=False)
                clear_conversation_history(**resolve_node_storage_paths(path, key))
                SessionDraftStore(path, key).path.unlink(missing_ok=True)
                store, live_key = live_target(self.core, node, key)
                store.clear(graph, live_key)
                # The retired identity prevents implicit/default and durable deliveries
                # from bringing deleted conversations back after a restart.
                write_session(path, {"id": key, "archived": True, "deleted": True})
            if cleared_unread:
                bump_node_event_seq(state)

        runtime_state_memory_store.update(path, clear)
        self._sessions_changed(graph, node, path)
        return {"ok": True}

    def deposit_node_session(self, node_id: str, session_id: str, payload: SessionDeposit,
                             graph_id: str = "", request: Request = None):
        graph, node, path = self._session_context(node_id, graph_id, request)
        service = self.core.knowledge_service
        result = {}

        def save(state):
            session = _session(path, session_id)
            try:
                service.catalog.get(payload.library_id)
                deposit = NodeKnowledgeDeposit(service.catalog.workspace, session_directory(path, session_id),
                                               graph, node, session_id)
                result.update(deposit.save_completed(
                    payload.library_id, session["title"], running=session_id in inflight_sessions(state),
                ))
            except KeyError as exc:
                raise HTTPException(404, "目标知识库不存在，请重新选择") from exc

        runtime_state_memory_store.update(path, save)
        if result["entry_ids"]:
            service.start()
        return result

    def acknowledge_node_session_completion(self, node_id: str, session_id: str, payload: dict,
                                            graph_id: str = "", request: Request = None):
        graph, node, path = self._session_context(node_id, graph_id, request)
        completion_id = payload.get("completion_id")
        if not isinstance(completion_id, str) or not re.fullmatch(r"[a-f0-9]{32}", completion_id):
            raise HTTPException(422, "a valid completion_id is required")
        changed = False
        read_cursor = None

        def acknowledge(state):
            nonlocal changed, read_cursor
            document = _session(path, session_id)
            if acknowledge_completion(path, document, completion_id):
                bump_node_event_seq(state)
                changed = True
            read_cursor = document.get("read_completion_cursor")

        runtime_state_memory_store.update(path, acknowledge)
        if changed:
            self.core.graph_events.publish(graph, {
                "event": "node_session_read", "node_instance_id": node, "session_id": session_id,
                "completion_cursor": read_cursor,
                "node_runtime": self.graph_runtime._node_runtime_event_payload(node, path),
            })
        return {"ok": True, "read_completion_cursor": read_cursor}

    def read_group_tasks(self, node_id: str, payload: GroupTaskReads, graph_id: str = "", request: Request = None):
        graph, node, path = self._session_context(node_id, graph_id, request)
        receipts = acknowledge_group_tasks(path, payload.completions)
        if receipts:
            self._sessions_changed(graph, node, path, read_cursors=receipts)
        return {"read_completion_cursors": receipts}

    def delete_node_session_history(self, node_id: str, session_id: str,
                                    payload: SessionMessageSelection | SessionTurnSelection,
                                    graph_id: str = "", request: Request = None):
        graph, node, path = self.visible_session_context(node_id, session_id, graph_id, request)
        result = delete_session_records(path, graph, node, session_id, payload)
        self._sessions_changed(graph, node)
        return result

    def get_node_session_history(self, node_id: str, session_id: str, graph_id: str = "",
                                 turn_id: str = "", request: Request = None):
        graph, node, path = self.visible_session_context(node_id, session_id, graph_id, request)
        paths = resolve_node_storage_paths(path, session_id)
        result = self.core.node_ops.get_node_instance_memory_from_paths(
            path, paths["memory_path"], paths["messages_path"], graph, node,
            history_mode="turn_details" if turn_id else "conversation", turn_id=turn_id,
            session_id=session_id,
        )
        return {"messages": result["messages"]}

    def visible_session_context(self, node_id: str, session_id: str, graph_id: str, request: Request):
        graph, node, path = self._session_context(node_id, graph_id, request, viewing=True)
        document = _session(path, session_id)
        if "group_chat_id" in document and not has_owner_access(request):
            raise HTTPException(404, "node session not found")
        return graph, node, path

    def get_node_session_live(self, node_id: str, session_id: str, graph_id: str = "", request: Request = None):
        graph, node, path = self._session_context(node_id, graph_id, request)
        document = _session(path, session_id)
        state = runtime_state_memory_store.snapshot(path)
        store, key = live_target(self.core, node, session_id)
        item = store.get(graph, key)
        messages_path = resolve_node_storage_paths(path, session_id)["messages_path"]
        try:
            info = os.stat(messages_path)
            history_version = f"{info.st_mtime_ns}:{info.st_size}"
        except FileNotFoundError:
            history_version = "empty"
        return {
            **build_live_output_payload(graph, node, item, snapshot=True),
            "history_version": history_version,
            "unread_completion_id": unread_completion(document),
            "active_turn_id": _active_turn(state, session_id),
            "node_state": session_state(state, session_id),
        }

    def stop_node_session(self, node_id: str, session_id: str, payload: dict,
                          graph_id: str = "", request: Request = None):
        _, _, path = self._session_context(node_id, graph_id, request)
        _session(path, session_id)
        turn_id = payload.get("turn_id")
        if not isinstance(turn_id, str) or not turn_id:
            raise HTTPException(422, "turn_id is required")
        state = runtime_state_memory_store.snapshot(path)
        if _active_turn(state, session_id) != turn_id or not self.core.node_cancellations.request(
            path, turn=(session_id, turn_id),
        ):
            raise HTTPException(409, "the selected turn is no longer running")
        return {"ok": True}
