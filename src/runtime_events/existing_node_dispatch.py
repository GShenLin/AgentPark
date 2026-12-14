from __future__ import annotations

import os
import re
from dataclasses import dataclass

from src.message_protocol import envelope_preview
from src.node_storage.node_config_service import node_config_service
from src.node_storage.node_session_drafts import DraftConflict, SessionDraftStore, publish_draft_change
from src.node_storage.node_session_store import SESSION_NODE_TYPES, SessionArchived, SessionNotFound, list_sessions

from .event_models import RuntimeEventEnvelope
from .workspace_changes import format_changed_files_lines


ACTION = "node.send"
VISIT_PREFIX = "runtime-event:"
MAX_HOPS = 16
PARAMS = frozenset({"graph_id", "mode", "message", "include_persisted"})


class DeliveryTargetMissing(ValueError):
    pass


@dataclass(frozen=True)
class ExistingNodeDelivery:
    graph_id: str
    node_id: str
    mode: str
    message: str
    include_persisted: bool

    @classmethod
    def compile(cls, target: str, params: dict, event: str) -> ExistingNodeDelivery:
        graph = params.get("graph_id")
        mode = params.get("mode")
        text = params.get("message", "")
        include = params.get("include_persisted", False)
        if params.keys() - PARAMS:
            raise ValueError("unsupported parameters for node.send")
        if not isinstance(graph, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", graph):
            raise ValueError("params.graph_id must identify the target graph")
        if not target or target in {".", ".."} or re.search(r'[<>:"/\\|?*\x00-\x1f]', target):
            raise ValueError("target must identify the target node")
        if mode not in ("message", "drafts"):
            raise ValueError("params.mode must be message or drafts")
        if not isinstance(text, str) or type(include) is not bool:
            raise ValueError("params.message must be text and params.include_persisted must be boolean")
        if mode == "drafts" and params.keys() & {"message", "include_persisted"}:
            raise ValueError("draft mode does not accept message or include_persisted")
        if include and event != "WorkPersisted":
            raise ValueError("persisted information can only be attached to WorkPersisted")
        if mode == "message" and not (text.strip() or include):
            raise ValueError("provide message text or attach persisted information")
        return cls(graph, target, mode, text, include)

    def target_config(self, runtime) -> tuple[str, str]:
        path = runtime._node_config_path(self.node_id, self.graph_id)
        if not path or not os.path.isfile(path):
            raise DeliveryTargetMissing(f"target node not found: {self.graph_id}/{self.node_id}")
        config = node_config_service.read_persistent_strict(path)
        type_id = config.get("type_id")
        if not type_id:
            raise ValueError("target node config is missing type_id")
        if self.mode == "drafts" and type_id not in SESSION_NODE_TYPES:
            raise ValueError("draft mode requires a target node with conversation sessions")
        return path, runtime._resolve_existing_node_id(self.graph_id, self.node_id)

    def send(self, core, envelope: RuntimeEventEnvelope) -> int:
        path, node = self.target_config(core.graph_runtime)
        source = f"{VISIT_PREFIX}{envelope.source_graph_id}/{envelope.source_node_id}"
        visited = [*envelope.delivery_chain, source]
        target = f"{VISIT_PREFIX}{self.graph_id}/{node}".casefold()
        if target in {key.casefold() for key in visited} or len(visited) > MAX_HOPS:
            raise ValueError(f"runtime event delivery loop or hop limit: {self.graph_id}/{node}")

        def admit(message: str | dict, session_id: str | None = None, *, new_session_title: str | None = None) -> dict:
            return core.graph_api._emit_graph_input(self.graph_id, {
                "from_id": node, "payload": message, "session_id": session_id,
            }, None, delivery_chain=tuple(visited), new_session_title=new_session_title)

        if self.mode == "message":
            text = self.message.strip()
            if self.include_persisted:
                text = "\n\n".join(filter(None, (text, _persisted_info(envelope))))
            admit(text, new_session_title=self._session_title(envelope, text))
            return 1

        count = 0
        failures = []
        for session in list_sessions(path):
            if session["archived"]:
                continue
            session_id = session["id"]
            try:
                store = SessionDraftStore(path, session_id)
                snapshot = store.read()
                if not snapshot.revision or not snapshot.draft.text.strip():
                    continue
                _, revision = store.send(snapshot.revision, lambda msg: admit(msg, session_id), require_text=True)
                publish_draft_change(core, self.graph_id, node, session_id, revision)
                count += 1
            except (DraftConflict, SessionArchived, SessionNotFound):
                # Another send/edit/archive won the race. Do not send stale text.
                continue
            except Exception as exc:
                failures.append(f"{session_id}: {type(exc).__name__}: {exc}")
        if failures:
            raise RuntimeError(f"{count} drafts sent; failed: {'; '.join(failures)}")
        return count

    def _session_title(self, envelope: RuntimeEventEnvelope, text: str) -> str:
        raw_preview = (
            str(envelope.payload.get("final_message_preview") or "").strip()
            if self.include_persisted
            else ""
        ) or text
        preview = envelope_preview(raw_preview, limit=48)
        source = envelope.source_node_id
        title = f"来自 {source} · {preview}" if preview else f"来自 {source}"
        return title[:120]


def _persisted_info(envelope: RuntimeEventEnvelope) -> str:
    lines = [f"Node persisted: {envelope.source_graph_id}/{envelope.source_node_id}", f"Trace: {envelope.trace_id}"]
    for key in ("session_id", "node_dir", "messages_path", "runtime_events_path", "user_context_path",
                "long_term_memory_path"):
        if value := envelope.payload.get(key):
            lines.append(f"{key}: {value}")
    lines.extend(format_changed_files_lines(envelope.payload))
    if preview := envelope.payload.get("final_message_preview"):
        lines.append(f"final_message_preview: {preview}")
    return "\n".join(lines)
