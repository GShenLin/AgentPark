"""Authorized, revision-checked mutations under the runner's queue lock."""
import os
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException, Request
from src.skills.message_selection import requested_skills
from src.player_teaching import notify_immediate_message

from src.node_storage.node_event_sequence import bump_node_event_seq
from src.node_storage.node_message_delivery import delivery_capability, queue_projection
from src.node_storage.node_session_store import (SESSION_NODE_TYPES, SessionNotFound, create_session, name_session_from_input,
                                read_session, resolve_implicit_session, session_directory, session_id_for_item)
from src.node_storage.node_session_turns import inflight_sessions, session_state
from .request_access import has_owner_access
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from .service_host import HostBoundService
from .shared import _read_json_dict


class NodeMessageQueue(HostBoundService):
    def _queue_context(self, node_id, graph_id, request):
        graph_id = self.graph_runtime._sanitize_graph_id(graph_id)
        node_id = self.graph_runtime._resolve_existing_node_id(graph_id, node_id)
        self.core.node_ops.require_node_visible(node_id, graph_id, request)
        path = self.graph_runtime._node_config_path(node_id, graph_id)
        if not path or not os.path.isfile(path):
            raise HTTPException(404, "node instance not found")
        actor = self.core.access_api.message_access_metadata(request)
        return graph_id, node_id, path, actor

    @staticmethod
    def _owns(item, actor, request):
        return has_owner_access(request) or bool(
            actor.get("_access_client_id") and
            item.get("_access_client_id") == actor["_access_client_id"])

    @staticmethod
    def _session(path, session_id, request):
        if not session_id:
            return resolve_implicit_session(path)["id"]
        if not has_owner_access(request):
            raise HTTPException(403, "node sessions require owner access")
        try:
            return read_session(path, session_id)["id"]
        except SessionNotFound as exc:
            raise HTTPException(404, str(exc)) from exc

    @staticmethod
    def _delivery_capability(path: str, session_id: str, config: dict) -> dict:
        steering = False
        if config.get("type_id") == "acp_agent_node":
            from src.harness.acp_session_state import session_supports_steering
            steering = session_supports_steering(session_directory(path, session_id), config)
        return delivery_capability(config, acp_steering_supported=steering)

    def get_node_message_queue(self, node_id: str, graph_id: str = "", request: Request = None, session_id: str = ""):
        _, _, path, actor = self._queue_context(node_id, graph_id, request)
        session_id = self._session(path, session_id, request)
        config = _read_json_dict(path)
        state = runtime_state_memory_store.snapshot(path)
        capability = self._delivery_capability(path, session_id, config)
        return {"items": [queue_projection(item) for item in state.get("pending", [])
                          if "queue_id" in item and session_id_for_item(item) == session_id
                          and self._owns(item, actor, request)],
                "capability": capability, "state": session_state(state, session_id),
                "can_start_session": has_owner_access(request) and config.get("type_id") in SESSION_NODE_TYPES}

    def update_node_message_queue(self, node_id: str, message_id: str, payload: dict,
                                  graph_id: str = "", request: Request = None, session_id: str = ""):
        graph_id, node_id, path, actor = self._queue_context(node_id, graph_id, request)
        selected_session = self._session(path, session_id, request)
        action, revision = payload.get("action"), payload.get("revision")
        if (not isinstance(action, str) or action not in {"edit", "delete", "send_now", "move", "new_session"}
                or type(revision) is not int or revision < 1):
            raise HTTPException(422, "action and positive integer revision are required")
        if action == "edit" and not isinstance(payload.get("text"), str):
            raise HTTPException(422, "text must be a string")
        if action == "move" and (not isinstance(payload.get("anchor_id"), str) or not payload["anchor_id"]
                or type(payload.get("anchor_revision")) is not int or payload["anchor_revision"] < 1
                or not isinstance(payload.get("position"), str) or payload["position"] not in {"before", "after"}):
            raise HTTPException(422, "anchor_id, positive anchor_revision and before/after position are required")
        config = _read_json_dict(path)
        capability = self._delivery_capability(path, selected_session, config)
        if action == "new_session":
            if not has_owner_access(request):
                raise HTTPException(403, "node sessions require owner access")
            if config.get("type_id") not in SESSION_NODE_TYPES:
                raise HTTPException(422, "this node type does not support sessions")
        created_session_id = None

        def mutate(state):
            nonlocal created_session_id
            if state.get("_delete_requested") or state.get("_stop_requested"):
                raise HTTPException(409, "智能体正在停止或删除，请稍后重试。")
            pending = state.get("pending", [])
            item = next((entry for entry in pending if entry.get("queue_id") == message_id), None)
            if item is None:
                raise HTTPException(409, "消息已交付或已删除，请刷新待发送列表。")
            if session_id_for_item(item) != selected_session or not self._owns(item, actor, request):
                raise HTTPException(404, "queued message not found")
            if item["queue_revision"] != revision or item["delivery"] != "queue":
                raise HTTPException(409, "消息已变更或正在交付，无法修改。")
            if action == "delete":
                pending.remove(item)
            elif action == "edit":
                # Edit only text; preserve attachments, skill selections, identity, and routing.
                other_parts = [part for part in item["payload"]["parts"] if part["type"] != "text"]
                text = payload["text"].strip()
                if not text and not other_parts:
                    raise HTTPException(422, "消息内容不能为空。")
                item["payload"]["parts"] = ([{"type": "text", "text": text}] if text else []) + other_parts
                item["queue_revision"] += 1
            elif action == "move":
                anchor = next((entry for entry in pending if entry.get("queue_id") == payload["anchor_id"]), None)
                if (anchor is None or anchor is item or session_id_for_item(anchor) != selected_session
                        or not self._owns(anchor, actor, request)):
                    raise HTTPException(409, "排序目标已变化，请刷新待发送列表。")
                if anchor["delivery"] != "queue" or anchor["queue_revision"] != payload["anchor_revision"]:
                    raise HTTPException(409, "排序目标已变更或正在交付，请刷新待发送列表。")
                # Reorder only this user's waiting slots in the selected session.
                # Other sessions and already released messages keep their slots.
                slots = [index for index, entry in enumerate(pending)
                         if entry.get("queue_id") and entry.get("delivery") == "queue"
                         and session_id_for_item(entry) == selected_session and self._owns(entry, actor, request)]
                ordered = [pending[index] for index in slots]
                ordered.remove(item)
                ordered.insert(ordered.index(anchor) + (payload["position"] == "after"), item)
                for index, entry in zip(slots, ordered):
                    pending[index] = entry
                item["queue_revision"] += 1
            elif action == "new_session":
                if state.get("state") == "stop":
                    raise HTTPException(409, "智能体已暂停，请先恢复智能体。")
                # Stable identity also covers retry after a queue-file write error.
                new_id = uuid5(NAMESPACE_URL, f"agentpark:queued-session:{item['queue_id']}").hex
                try:
                    session = read_session(path, new_id, active=True)
                except SessionNotFound:
                    session = create_session(path, None, session_id=new_id)
                name_session_from_input(path, session, item)
                item["session_id"] = new_id
                item.pop("uses_node_goal", None)
                item.pop("_restart_recovery", None)
                item["queue_revision"] += 1
                created_session_id = new_id
            else:
                if capability["mode"] == "unsupported":
                    raise HTTPException(409, capability["description"])
                if state.get("state") == "stop":
                    raise HTTPException(409, "智能体已暂停，请先恢复智能体。")
                inflight = inflight_sessions(state).get(selected_session)
                if (isinstance(inflight, dict) and inflight.get("_access_role") == "nondeveloper"
                        and requested_skills(item["payload"])):
                    raise HTTPException(409, "当前任务权限不同，此消息需等待下一轮处理。")
                if (isinstance(inflight, dict) and inflight.get("_access_role") != "nondeveloper"
                        and item.get("_access_role") == "nondeveloper"):
                    raise HTTPException(409, "当前任务权限不同，此消息需等待下一轮处理。")
                item["delivery"] = "immediate"
                item["queue_revision"] += 1
                # Preserve release order if several send-now requests race with settlement.
                pending.remove(item)
                index = next((i for i, entry in enumerate(pending)
                              if entry.get("delivery") != "immediate"), len(pending))
                pending.insert(index, item)
            state["pending_count"] = len(pending)
            bump_node_event_seq(state)

        runtime_state_memory_store.update(path, mutate)
        if action == "send_now" and has_owner_access(request):
            notify_immediate_message(graph_id, session_directory(path, selected_session))
        self.graph_runtime._log_graph_event(graph_id, "message_queue_updated", node_id=node_id,
                                           message_id=message_id, action=action)
        if created_session_id:
            self.core.graph_events.publish(graph_id, {"event": "node_sessions_changed", "node_instance_id": node_id})
            self.graph_runtime._ensure_graph_runner(graph_id)
        self.graph_runtime._wake_graph_runner(graph_id)
        result = self.get_node_message_queue(node_id, graph_id, request, session_id)
        if created_session_id:
            result["created_session_id"] = created_session_id
        return result
