import os
import uuid

from fastapi import Request

from .domain_base import DomainBase
from .graph_runtime_registry import GraphConfigReadError
from .mobile_project_entry import latest_project_conversation
from .node_notes import NodeNotesDataError, normalize_node_notes
from src.node_storage.node_session_store import live_target
from .request_access import has_owner_access, is_local_desktop_request
from .shared import (
    HTTPException,
    _get_runtime_root,
    _set_node_config_last_message,
    envelope_preview,
    envelope_text,
    normalize_envelope,
)


LOCAL_PC_ID = "local"


class MobileApiDomain(DomainBase):
    def _local_pc_name(self) -> str:
        return self.core.peer_api.device_name

    def _runtime_instance(self) -> dict:
        runtime_root = _get_runtime_root()
        instance_name = os.path.basename(os.path.normpath(runtime_root))
        if not instance_name:
            raise HTTPException(status_code=500, detail="failed to resolve runtime instance folder")
        return {
            "id": instance_name,
            "name": instance_name,
            "path": runtime_root,
        }

    def _require_local_pc(self, pc_id: str) -> None:
        if str(pc_id or "").strip() != LOCAL_PC_ID:
            raise HTTPException(status_code=404, detail="PC target not found")

    def _list_graph_summaries(self, request: Request = None) -> list[dict]:
        instance = self._runtime_instance()
        payload = self.core.graph_api.list_graphs(request)
        graphs = payload.get("graphs") if isinstance(payload, dict) else None
        if not isinstance(graphs, list):
            raise HTTPException(status_code=500, detail="invalid graph list response")

        result = []
        for item in graphs:
            if not isinstance(item, dict):
                raise HTTPException(status_code=500, detail="invalid graph list item")
            graph_id = str(item.get("id") or "").strip()
            graph_name = str(item.get("name") or "").strip()
            if not graph_id or not graph_name:
                raise HTTPException(status_code=500, detail="graph list item is missing id or name")
            result.append(
                {
                    "id": graph_id,
                    "name": graph_name,
                    "display_name": f"{instance['name']}.{graph_name}",
                    "instance_id": instance["id"],
                    "instance_name": instance["name"],
                    "instance_path": instance["path"],
                    "updated_at": item.get("updated_at"),
                    "readonly": bool(item.get("readonly")),
                    "deletable": bool(item.get("deletable", not item.get("readonly"))),
                    "editable": bool(item.get("editable", True)),
                    "private": item["private"],
                    "visibility_editable": item["visibility_editable"],
                    "folder_openable": request is not None and os.name == "nt" and is_local_desktop_request(request),
                }
            )
        return result

    def _mobile_node_from_config(self, item: dict, graph_id: str, node_notes: dict[str, str]) -> dict:
        node_id = str(item.get("node_id") or "").strip()
        type_id = str(item.get("type_id") or "").strip()
        if not node_id or not type_id:
            raise HTTPException(status_code=500, detail="node list item is missing node_id or type_id")
        return {
            "id": node_id,
            "name": str(item.get("DisplayName") or node_id),
            "type_id": type_id,
            "graph_id": graph_id,
            "note": node_notes.get(node_id, ""),
            "state": item.get("state"),
            "pending_count": item.get("pending_count"),
            "node_event_seq": int(item.get("node_event_seq") or 0),
            "has_inflight": isinstance(item.get("inflight"), dict),
            "has_unread_session": bool(item.get("has_unread_session")),
            "stop_requested": bool(item.get("_stop_requested")),
            "last_message": item.get("last_message"),
            "last_run_at": item.get("last_run_at"),
            "last_runtime_event": item.get("last_runtime_event"),
            "runtime_tool_calls": item.get("runtime_tool_calls"),
            "goal": str(item.get("goal") or ""),
            "goal_state": item.get("goal_state") if isinstance(item.get("goal_state"), dict) else None,
            "input_num": item.get("input_num"),
            "output_num": item.get("output_num"),
        }

    def _list_mobile_nodes_for_graph(self, graph_id: str, request: Request = None) -> list[dict]:
        try:
            graph = self.graph_runtime._read_graph_config(graph_id)
            node_notes = normalize_node_notes(graph.get("node_notes"))
        except (GraphConfigReadError, NodeNotesDataError) as exc:
            raise HTTPException(status_code=500, detail=str(exc))
        payload = self.core.node_ops.list_node_instance_configs(graph_id, request=request)
        nodes = payload.get("nodes") if isinstance(payload, dict) else None
        if not isinstance(nodes, list):
            raise HTTPException(status_code=500, detail="invalid node list response")

        result = []
        for item in nodes:
            if not isinstance(item, dict):
                raise HTTPException(status_code=500, detail="invalid node list item")
            result.append(self._mobile_node_from_config(item, graph_id, node_notes))
        return result

    def _mobile_node_snapshot(self, graph_id: str, node_id: str, request: Request = None) -> dict:
        for item in self._list_mobile_nodes_for_graph(graph_id, request):
            item_id = str(item.get("id") or "").strip()
            if item_id == node_id:
                return item
        raise HTTPException(status_code=500, detail="sent node is missing from mobile node snapshot")

    def _mobile_node_conversation_snapshot(self, graph_id: str, node_id: str, history_mode: str = "conversation", turn_id: str = ""):
        return self.core.node_ops.get_node_instance_memory(
            node_id,
            max_chars=None,
            graph_id=graph_id,
            messages_limit=None,
            history_mode=history_mode,
            turn_id=turn_id,
        )

    def _require_graph(self, graph_id: str, request: Request = None) -> str:
        safe_graph_id = self.graph_runtime._sanitize_graph_id(graph_id)
        if not safe_graph_id:
            raise HTTPException(status_code=400, detail="invalid graph id")
        if not any(item["id"] == safe_graph_id for item in self._list_graph_summaries(request)):
            raise HTTPException(status_code=404, detail="graph not found")
        return safe_graph_id

    def list_mobile_pcs(self):
        instance = self._runtime_instance()
        return {
            "pcs": [
                {
                    "id": LOCAL_PC_ID,
                    "name": self._local_pc_name(),
                    "instance_count": 1,
                    "instances": [instance],
                }
            ]
        }

    def get_mobile_device_directory(self, request: Request) -> dict[str, str | None]:
        self.core.access_api.require_registered_user(request)
        server_ip = self.core.peer_api.service.store.settings.server_ip
        return {"server_ip": server_ip or None}

    def list_mobile_graphs(self, pc_id: str, request: Request = None):
        self._require_local_pc(pc_id)
        instance = self._runtime_instance()
        return {
            "pc_id": LOCAL_PC_ID,
            "instances": [
                {
                    **instance,
                    "graphs": self._list_graph_summaries(request),
                }
            ],
        }

    def list_mobile_nodes(self, pc_id: str, graph_id: str, request: Request = None):
        self._require_local_pc(pc_id)
        safe_graph_id = self._require_graph(graph_id, request)
        return {
            "pc_id": LOCAL_PC_ID,
            "graph_id": safe_graph_id,
            "nodes": self._list_mobile_nodes_for_graph(safe_graph_id, request),
        }

    def get_mobile_project_entry(self, pc_id: str, graph_id: str, request: Request):
        self._require_local_pc(pc_id)
        safe_graph_id = self._require_graph(graph_id, request)
        nodes = self._list_mobile_nodes_for_graph(safe_graph_id, request)
        return {
            "nodes": nodes,
            "conversation": latest_project_conversation(
                self.graph_runtime, safe_graph_id, nodes, owner_access=has_owner_access(request),
            ),
        }

    def get_mobile_node_conversation(
        self,
        pc_id: str,
        graph_id: str,
        node_id: str,
        request: Request = None,
        history_mode: str = "conversation",
        turn_id: str = "",
    ):
        self._require_local_pc(pc_id)
        safe_graph_id = self._require_graph(graph_id, request)
        safe_node_id = self.graph_runtime._sanitize_node_id(node_id)
        if not safe_node_id:
            raise HTTPException(status_code=400, detail="invalid node id")
        safe_node_id = self.graph_runtime._resolve_existing_node_id(safe_graph_id, safe_node_id)
        self.core.node_ops.require_node_visible(safe_node_id, safe_graph_id, request)
        return self._mobile_node_conversation_snapshot(safe_graph_id, safe_node_id, history_mode=history_mode, turn_id=turn_id)

    def delete_mobile_node_message(
        self,
        pc_id: str,
        graph_id: str,
        node_id: str,
        message_id: str,
        request: Request = None,
    ):
        self._require_local_pc(pc_id)
        safe_graph_id = self._require_graph(graph_id, request)
        safe_node_id = self.graph_runtime._sanitize_node_id(node_id)
        if not safe_node_id:
            raise HTTPException(status_code=400, detail="invalid node id")
        safe_node_id = self.graph_runtime._resolve_existing_node_id(safe_graph_id, safe_node_id)
        self.core.node_ops.require_node_visible(safe_node_id, safe_graph_id, request)
        return self.core.node_ops.delete_node_instance_memory_message(
            safe_node_id,
            message_id,
            graph_id=safe_graph_id,
        )

    def delete_mobile_node_messages(
        self,
        pc_id: str,
        graph_id: str,
        node_id: str,
        payload: dict,
        request: Request = None,
    ):
        self._require_local_pc(pc_id)
        safe_graph_id = self._require_graph(graph_id, request)
        safe_node_id = self.graph_runtime._sanitize_node_id(node_id)
        if not safe_node_id:
            raise HTTPException(status_code=400, detail="invalid node id")
        safe_node_id = self.graph_runtime._resolve_existing_node_id(safe_graph_id, safe_node_id)
        self.core.node_ops.require_node_visible(safe_node_id, safe_graph_id, request)
        return self.core.node_ops.delete_node_instance_memory_messages(
            safe_node_id,
            payload,
            graph_id=safe_graph_id,
        )

    def delete_mobile_node_turn(
        self,
        pc_id: str,
        graph_id: str,
        node_id: str,
        payload: dict,
        request: Request = None,
    ):
        self._require_local_pc(pc_id)
        safe_graph_id = self._require_graph(graph_id, request)
        safe_node_id = self.graph_runtime._sanitize_node_id(node_id)
        if not safe_node_id:
            raise HTTPException(status_code=400, detail="invalid node id")
        safe_node_id = self.graph_runtime._resolve_existing_node_id(safe_graph_id, safe_node_id)
        self.core.node_ops.require_node_visible(safe_node_id, safe_graph_id, request)
        return self.core.node_ops.delete_node_instance_memory_turn(
            safe_node_id,
            payload,
            graph_id=safe_graph_id,
        )

    def send_mobile_node_message(
        self,
        pc_id: str,
        graph_id: str,
        node_id: str,
        payload: dict,
        request: Request = None,
        history_mode: str = "conversation",
    ):
        self._require_local_pc(pc_id)
        safe_graph_id = self._require_graph(graph_id, request)
        safe_node_id = self.graph_runtime._sanitize_node_id(node_id)
        if not safe_node_id:
            raise HTTPException(status_code=400, detail="invalid node id")
        message = (payload or {}).get("payload")
        if message is None:
            message = (payload or {}).get("message")
        if message is None:
            raise HTTPException(status_code=400, detail="message is required")
        message = normalize_envelope(message, default_role="user")
        trace_id = str((payload or {}).get("trace_id") or "").strip() or uuid.uuid4().hex
        text_full = envelope_text(message).strip()
        text_preview = envelope_preview(message)
        safe_node_id = self.graph_runtime._resolve_existing_node_id(safe_graph_id, safe_node_id)
        self.core.node_ops.require_node_visible(safe_node_id, safe_graph_id, request)
        result = self.core.node_ops.enqueue_node_instance_pending(
            safe_node_id,
            {
                "payload": message,
                "trace_id": trace_id,
                "idempotency_key": trace_id,
                "depth": 0,
                "visited": [],
                "from": safe_node_id,
                "source": "emit",
            },
            graph_id=safe_graph_id,
            request=request,
        )
        duplicate = bool(result.get("duplicate"))
        if not duplicate:
            store, key = live_target(self.core, safe_node_id, result["session_id"])
            store.publish_event(
                safe_graph_id,
                key,
                "node_input",
                {"type": "node_input", "text": text_full or text_preview},
                trace_id=trace_id,
            )
        return {
            "ok": True,
            "queued": True,
            "duplicate": duplicate,
            "trace_id": trace_id,
            "pending_count": result.get("pending_count"),
            "node": self._mobile_node_snapshot(safe_graph_id, safe_node_id, request),
            "conversation": self._mobile_node_conversation_snapshot(
                safe_graph_id,
                safe_node_id,
                history_mode=history_mode,
            ),
        }


__all__ = ["MobileApiDomain", "LOCAL_PC_ID"]
