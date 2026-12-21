import os
import time
import uuid
from typing import Annotated

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .route_parser import NodeRouteParser
from .service_host import HostBoundService
from .shared import (
    HTTPException,
    _append_node_pending,
    _pop_node_pending,
    _preview_text,
    _read_json_dict,
    envelope_preview,
    normalize_envelope,
)
from src.node_storage.state_store import NodeDeletingError
from src.player_teaching import offer_teaching
from src.node_storage.node_mid_turn_inputs import is_direct_user_input
from src.node_storage.node_message_delivery import GROUP_TASK_SOURCES, prepare_queued_message
from src.node_storage.node_session_store import (SESSION_NODE_TYPES, SessionArchived, SessionNotFound,
                                                 session_directory, session_id_for_item)
from .node_skill_selection import read_skill_selection, validate_skill_selection
from .request_access import has_owner_access


class SessionMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    trace_id: Annotated[uuid.UUID, Field(strict=False)]


class NodeInstanceQueue(HostBoundService):
    def send_session_message(self, node_id: str, session_id: str, payload: SessionMessage,
                             graph_id: str = "", request: Request = None):
        graph, node, _ = self.core.node_ops.visible_session_context(node_id, session_id, graph_id, request)
        trace = str(payload.trace_id)
        return self._enqueue(node, {
            "session_id": session_id, "payload": payload.text, "source": "emit", "from": node,
            "trace_id": trace, "idempotency_key": trace,
        }, graph, request)

    def enqueue_node_instance_pending(
        self,
        node_id: str,
        payload: dict,
        graph_id: str = "",
        request: Request = None,
    ):
        source = str((payload or {}).get("source") or "").strip()
        if source in {"group_notice", "group_task", "group_task_feedback", "group_task_help", "cron"} and request is not None:
            raise HTTPException(422, f"{source} messages require internal dispatch")
        if (payload or {}).get("session_id") is not None and not has_owner_access(request):
            raise HTTPException(403, "node sessions require owner access")
        return self._enqueue(node_id, payload, graph_id, request)

    def enqueue_session_task(self, node_id: str, payload: dict, *, graph_id: str, title: str):
        # Internal only. Public queue calls cannot create sessions by supplying a field.
        return self._enqueue(node_id, payload, graph_id, None, new_session_title=title)

    def enqueue_group_chat(self, node_id: str, payload: dict, *, graph_id: str, group_id: str, title: str):
        return self._enqueue(node_id, payload, graph_id, None, new_session_title=title, group_chat_id=group_id)

    def _enqueue(self, node_id: str, payload: dict, graph_id: str, request: Request | None,
                 *, new_session_title: str | None = None, group_chat_id: str | None = None):
        admission_started = time.perf_counter()
        safe_graph_id = self.graph_runtime._sanitize_graph_id(graph_id)
        safe_node_id = self.graph_runtime._resolve_existing_node_id(safe_graph_id, node_id)
        config_path = self.graph_runtime._node_config_path(safe_node_id, safe_graph_id)
        if not config_path or not os.path.exists(config_path):
            raise HTTPException(status_code=404, detail="node instance not found")
        message = (payload or {}).get("payload")
        if message is None:
            raise HTTPException(status_code=400, detail="payload is required")
        message = normalize_envelope(message, default_role="user")
        trace_id = str((payload or {}).get("trace_id") or "").strip() or uuid.uuid4().hex
        item = {
            "payload": message,
            "depth": int((payload or {}).get("depth") or 0) if isinstance((payload or {}).get("depth"), int) else 0,
            "visited": [str(v) for v in ((payload or {}).get("visited") or []) if v] if isinstance((payload or {}).get("visited"), list) else [],
            "trace_id": trace_id,
            "from_output_index": NodeRouteParser.parse_port_index((payload or {}).get("from_output_index")) or 0,
            "to_input_index": NodeRouteParser.parse_port_index((payload or {}).get("to_input_index")) or 0,
            "_runtime_owner_id": getattr(self.core, "runtime_owner_id", ""),
        }
        if request is not None:
            item.update(self.core.access_api.message_access_metadata(request))
        else:
            for key in ("_access_client_id", "_access_username", "_access_role", "_access_ip"):
                value = (payload or {}).get(key)
                if isinstance(value, str) and value.strip():
                    item[key] = value.strip()
        session_id = (payload or {}).get("session_id")
        if session_id is not None:
            if not isinstance(session_id, str) or not session_id or _read_json_dict(config_path).get("type_id") not in SESSION_NODE_TYPES:
                raise HTTPException(422, "invalid session target for this node")
            item["session_id"] = session_id
        if group_chat_id is not None:
            if _read_json_dict(config_path).get("type_id") not in SESSION_NODE_TYPES:
                raise HTTPException(422, "this node does not support group chat sessions")
            item["group_chat_id"] = group_chat_id
        if isinstance((payload or {}).get("link_id"), str) and str((payload or {}).get("link_id")).strip():
            item["link_id"] = str((payload or {}).get("link_id")).strip()
        if isinstance((payload or {}).get("from"), str) and str((payload or {}).get("from")).strip():
            item["from"] = self.graph_runtime._sanitize_node_id((payload or {}).get("from"))
        if isinstance((payload or {}).get("source"), str) and str((payload or {}).get("source")).strip():
            item["source"] = str((payload or {}).get("source")).strip()
        if isinstance((payload or {}).get("idempotency_key"), str) and str((payload or {}).get("idempotency_key")).strip():
            item["idempotency_key"] = str((payload or {}).get("idempotency_key")).strip()
        direct_input = is_direct_user_input(item, safe_node_id, developer_only=False)
        queue_managed = direct_input or item.get("source") in GROUP_TASK_SOURCES
        names = read_skill_selection(message)
        if names:
            self.core.node_ops.require_node_visible(safe_node_id, safe_graph_id, request)
            config = _read_json_dict(config_path)
            validate_skill_selection(names, type_id=config.get("type_id"), access_role=item.get("_access_role"))
            if not direct_input:
                raise HTTPException(422, "Skill selection requires direct user input.")
        if queue_managed:
            message["trace_id"] = trace_id
            prepare_queued_message(item)
        try:
            if names:
                self.core.node_ops.validate_node_skill_selection(
                    names, {**config, "graph_id": safe_graph_id}, message, config_path, session_id or "",
                )
            appended = _append_node_pending(config_path, item, new_session_title=new_session_title)
            admission_ms = round((time.perf_counter() - admission_started) * 1000, 3)
        except NodeDeletingError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except SessionNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except SessionArchived as exc:
            raise HTTPException(409, str(exc)) from exc
        cfg = _read_json_dict(config_path)
        pending = cfg.get("pending")
        pending_count = len(pending) if isinstance(pending, list) else 0
        if not appended:
            return {"ok": True, "duplicate": True, "pending_count": pending_count}
        if (direct_input and request is not None and has_owner_access(request)
                and not group_chat_id and new_session_title is None):
            offer_teaching(safe_graph_id, session_directory(config_path, session_id_for_item(item)),
                           trace_id, message)
        if new_session_title is not None and "session_id" in item:
            self.core.graph_events.publish(safe_graph_id, {
                "event": "node_session_enqueued", "node_instance_id": safe_node_id, "session_id": item["session_id"],
            })
        self.graph_runtime._log_graph_event(
            safe_graph_id,
            "pending_enqueue_api",
            trace_id=trace_id,
            node_id=safe_node_id,
            session_id=session_id_for_item(item),
            **({"at_epoch_ms": item["_enqueued_at_epoch_ms"], "message_id": item["queue_id"]} if queue_managed else {}),
            admission_ms=admission_ms,
            depth=item.get("depth"),
            link_id=item.get("link_id"),
            from_node=item.get("from"),
            from_output_index=item.get("from_output_index"),
            to_input_index=item.get("to_input_index"),
            source=item.get("source"),
            pending_count=pending_count,
            payload_preview=_preview_text(envelope_preview(message)),
        )
        self.graph_runtime._ensure_graph_runner(safe_graph_id)
        self.graph_runtime._wake_graph_runner(safe_graph_id)
        return {"ok": True, "duplicate": False, "pending_count": pending_count, "session_id": session_id_for_item(item)}

    def pop_node_instance_pending(self, node_id: str, payload: dict, graph_id: str = ""):
        safe_graph_id = self.graph_runtime._sanitize_graph_id(graph_id)
        safe_node_id = self.graph_runtime._resolve_existing_node_id(safe_graph_id, node_id)
        config_path = self.graph_runtime._node_config_path(safe_node_id, safe_graph_id)
        if not config_path or not os.path.exists(config_path):
            raise HTTPException(status_code=404, detail="node instance not found")
        return {"ok": True, "item": _pop_node_pending(config_path)}
