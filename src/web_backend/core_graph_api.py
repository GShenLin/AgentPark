import time

from .domain_base import DomainBase
from .shared import *
from .graph_api_storage import GraphApiStorage
from .graph_configuration import GraphConfiguration
from .graph_visibility import GraphVisibilityService
from .node_visibility import NodeVisibilityService
from .graph_runtime_registry import GraphConfigReadError
from src.node_storage.node_state_machine import parse_node_state
from src.node_storage.node_session_drafts import DraftConflict, SessionDraftStore, publish_draft_change
from src.node_storage.node_session_store import SESSION_NODE_TYPES, SessionArchived, SessionNotFound, live_target, read_session, session_directory, session_id_for_item
from .node_skill_selection import read_skill_selection, validate_skill_selection
from .request_access import has_owner_access
from src.player_teaching import offer_teaching
from src.node_storage.state_store import NodeDeletingError
from fastapi import Request, Response
from fastapi.responses import StreamingResponse
from ..workspace_settings import (
    read_startup_graph_settings,
    save_startup_graph_settings,
)


class GraphApiDomain(DomainBase):
    def _resolve_config_trigger_message(self, type_id: str, cfg: dict, text_full: str) -> object | None:
        safe_type_id = str(type_id or "").strip()
        if text_full:
            return None
        if safe_type_id == "basic_trigger_node":
            trigger_output = cfg.get("OutputText")
            if trigger_output is None:
                trigger_output = cfg.get("output_text")
            if trigger_output is not None:
                return str(trigger_output)
        if safe_type_id == "console_command_node":
            command = str(cfg.get("Command") or "").strip()
            if command:
                return command
        return None

    def _iter_service_targets(self) -> tuple[object, ...]:
        try:
            cached = object.__getattribute__(self, "_service_targets_cache")
        except AttributeError:
            cached = None
        if cached is None:
            cached = (GraphVisibilityService(self), NodeVisibilityService(self), GraphApiStorage(self), GraphConfiguration(self))
            object.__setattr__(self, "_service_targets_cache", cached)
        return cached

    def get_startup_graph_config(self, request: Request = None):
        cfg = read_startup_graph_settings()
        graph_id = self.graph_runtime._sanitize_graph_id(cfg.get("graph_id") or self.default_graph_id)
        graph_name = str(cfg.get("graph_name") or "").strip() or graph_id
        try:
            self.require_graph_visible(graph_id, request)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            visible_graphs = self.list_graphs(request).get("graphs", [])
            if not visible_graphs:
                raise HTTPException(status_code=404, detail="no public graph found") from exc
            first_graph = visible_graphs[0]
            graph_id = str(first_graph.get("id") or "").strip()
            graph_name = str(first_graph.get("name") or graph_id).strip() or graph_id
        return {"graph_id": graph_id, "graph_name": graph_name}

    def set_startup_graph_config(self, payload: dict, request: Request = None):
        graph_id = str((payload or {}).get("graph_id") or "").strip()
        graph_name = str((payload or {}).get("graph_name") or "").strip()
        if not graph_id:
            raise HTTPException(status_code=400, detail="graph_id is required")

        safe_graph_id = self.graph_runtime._sanitize_graph_id(graph_id)
        self.require_graph_visible(safe_graph_id, request)
        try:
            save_startup_graph_settings(safe_graph_id, graph_name or safe_graph_id)
        except Exception:
            raise HTTPException(status_code=500, detail="failed to write .cache/startup_graph.json")
        return {"ok": True, "graph_id": safe_graph_id, "graph_name": graph_name or safe_graph_id}

    def emit_event_by_key(self, payload: dict):
        event_key = str((payload or {}).get("event_key") or "").strip()
        if not event_key:
            raise HTTPException(status_code=400, detail="event_key is required")

        event_payload = (payload or {}).get("payload")
        if event_payload is None:
            event_payload = (payload or {}).get("message")
        if event_payload is None:
            event_payload = (payload or {}).get("input")
        event_payload = normalize_envelope(event_payload, default_role="assistant")

        source_graph_id = self.graph_runtime._sanitize_graph_id((payload or {}).get("graph_id") or self.default_graph_id)
        trace_id = str((payload or {}).get("trace_id") or "").strip() or uuid.uuid4().hex
        next_visited = []
        try:
            tasks = self.graph_runtime._collect_event_dispatch_tasks(
                source_graph_id=source_graph_id,
                source_node_id="__external_event__",
                event_key=event_key,
                route_payload=event_payload,
                trace_id=trace_id,
                next_visited=next_visited,
            )
        except GraphConfigReadError as exc:
            raise HTTPException(status_code=500, detail=str(exc))

        if not tasks:
            self.graph_runtime._log_graph_event(
                source_graph_id,
                "external_event_emit_no_target",
                trace_id=trace_id,
                event_key=event_key,
                payload_preview=_preview_text(envelope_preview(event_payload)),
            )
            return {"ok": True, "queued": 0, "trace_id": trace_id, "event_key": event_key}

        for task in tasks:
            task["source"] = "event_dispatch_external"
        enqueued = self.graph_runtime._enqueue_graph_tasks(
            tasks, source_graph_id, "__external_event__", trace_id, next_visited,
        )
        self.graph_runtime._log_graph_event(
            source_graph_id,
            "external_event_emit_enqueued",
            trace_id=trace_id,
            event_key=event_key,
            payload_preview=_preview_text(envelope_preview(event_payload)),
            queued=enqueued,
        )
        return {"ok": True, "queued": enqueued, "trace_id": trace_id, "event_key": event_key}

    def notify_ue_build_success(self, payload: dict):
        event_payload = (payload or {}).get("payload")
        if event_payload is None:
            event_payload = (payload or {}).get("message")
        if event_payload is None:
            project_name = str((payload or {}).get("project_name") or "").strip()
            target_name = str((payload or {}).get("target_name") or "").strip()
            target_platform = str((payload or {}).get("target_platform") or "").strip()
            target_configuration = str((payload or {}).get("target_configuration") or "").strip()
            timestamp = str((payload or {}).get("timestamp") or "").strip()
            event_payload = (
                f"[UE Build Success] project={project_name} target={target_name} "
                f"platform={target_platform} config={target_configuration} ts={timestamp}"
            )

        forwarded_payload = {
            "event_key": str((payload or {}).get("event_key") or "UE_Buid_Success"),
            "payload": event_payload,
            "graph_id": (payload or {}).get("graph_id"),
            "trace_id": (payload or {}).get("trace_id"),
        }
        return self.emit_event_by_key(forwarded_payload)

    def stop_node_run(self, run_id: str, request: Request = None):
        run = self.node_runs.get(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="run not found")
        graph_id = str(run.get("graph_id") or "").strip()
        node_instance_id = str(run.get("node_instance_id") or "").strip()
        if graph_id and node_instance_id:
            self.core.node_ops.require_node_visible(node_instance_id, graph_id, request)
        if run["status"] == "running":
            try:
                run["process"].terminate()
                run["process"].join(timeout=0.2)
            except Exception:
                pass
            run["status"] = "stopped"
            cfg_path = run.get("node_config_path")
            if isinstance(cfg_path, str) and cfg_path:
                _transition_node_config_to_idle(cfg_path)
        return {"status": run["status"]}

    def start_graph_runner(self, graph_id: str, request: Request = None):
        safe_id = self.graph_runtime._sanitize_graph_id(graph_id)
        self.require_graph_visible(safe_id, request)
        self.graph_runtime._ensure_graph_runner(safe_id)
        self.graph_runtime._log_graph_event(safe_id, "runner_start_api")
        return {"ok": True, "graph_id": safe_id}

    def get_graph_runner_status(self, graph_id: str, request: Request = None):
        safe_id = self.graph_runtime._sanitize_graph_id(graph_id)
        self.require_graph_visible(safe_id, request)
        return self.graph_runtime._runner_status(safe_id)

    def stream_app_events(self, request: Request = None):
        def encode_event(item: dict) -> str:
            return f"data: {json.dumps(item, ensure_ascii=False)}\n\n"

        async def events():
            last_version = self.core.graph_events.get_global_version()
            yield encode_event({"event": "stream_snapshot", "stream_snapshot": True, "global_version": last_version})
            while True:
                if request is not None and await request.is_disconnected():
                    break
                batch = await self.core.graph_events.wait_for_global_changes_async(last_version, timeout=15.0, max_batch=64)
                if not batch:
                    yield ": keep-alive\n\n"
                    continue
                frames: list[str] = []
                for item in batch:
                    last_version = int(item.get("global_version") or last_version)
                    event_name = str(item.get("event") or "").strip()
                    if event_name == "stream_gap":
                        frames.append(encode_event(item))
                        continue
                    if event_name == "catalog_changed":
                        payload = dict(item)
                        payload["global_version"] = last_version
                        frames.append(encode_event(payload))
                        continue
                    graph_id = self.graph_runtime._sanitize_graph_id(item.get("graph_id") or self.default_graph_id)
                    try:
                        self.require_graph_visible(graph_id, request)
                        if event_name in {"node_live", "node_session_draft_changed"}:
                            if event_name == "node_session_draft_changed" and not has_owner_access(request):
                                continue
                            node_id = str(item.get("node_instance_id") or item.get("node_id") or "").strip()
                            self.core.node_ops.require_node_visible(node_id, graph_id, request)
                    except HTTPException as exc:
                        if exc.status_code == 404:
                            continue
                        raise
                    payload = self.sanitize_graph_event_for_request(graph_id, item, request)
                    payload["graph_id"] = graph_id
                    payload["global_version"] = last_version
                    frames.append(encode_event(payload))
                if frames:
                    yield "".join(frames)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @staticmethod
    def retire_legacy_event_stream():
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    def emit_graph(self, graph_id: str, payload: dict, request: Request = None):
        if "draft_revision" not in payload:
            return self._emit_graph_input(graph_id, payload, request)
        revision, session_id, node_id = (payload.get(key) for key in ("draft_revision", "session_id", "from_id"))
        if not all(isinstance(value, str) and value for value in (revision, session_id, node_id)) or "payload" in payload:
            raise HTTPException(422, "draft sends require a session, node and revision instead of a payload")
        graph, node, path = self.core.node_ops._session_context(node_id, graph_id, request)
        self.require_graph_visible(graph, request)
        self.core.node_ops.require_node_visible(node, graph, request)
        try:
            result, next_revision = SessionDraftStore(path, session_id).send(
                revision, lambda message: self._emit_graph_input(graph, {**payload, "payload": message}, request),
            )
        except SessionNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except (SessionArchived, DraftConflict) as exc:
            raise HTTPException(409, str(exc)) from exc
        publish_draft_change(self.core, graph, node, session_id, next_revision)
        return {**result, "draft_revision": next_revision}

    def _emit_graph_input(self, graph_id: str, payload: dict, request: Request | None, *,
                          delivery_chain: tuple[str, ...] = (),
                          new_session_title: str | None = None):
        admitted_from = time.perf_counter()
        safe_graph_id = self.graph_runtime._sanitize_graph_id(graph_id)
        self.require_graph_visible(safe_graph_id, request)
        trace_id = (payload or {}).get("trace_id")
        if not isinstance(trace_id, str) or not trace_id.strip():
            trace_id = uuid.uuid4().hex
        trace_id = trace_id.strip()
        from_id = (payload or {}).get("from_id")
        if from_id is None:
            from_id = (payload or {}).get("from")
        message = (payload or {}).get("payload")
        if message is None:
            message = (payload or {}).get("input")
        if not isinstance(from_id, str) or not from_id.strip():
            raise HTTPException(status_code=400, detail="from_id is required")
        if message is None:
            raise HTTPException(status_code=400, detail="payload is required")
        message = normalize_envelope(message, default_role="user")
        message["trace_id"] = trace_id
        text_full = envelope_text(message).strip()
        text_preview = envelope_preview(message)

        safe_from_id = self.graph_runtime._resolve_existing_node_id(safe_graph_id, from_id)
        self.core.node_ops.require_node_visible(safe_from_id, safe_graph_id, request)
        config_path = self.graph_runtime._node_config_path(safe_from_id, safe_graph_id)
        if not config_path or not os.path.exists(config_path):
            raise HTTPException(status_code=404, detail="node instance not found")

        cfg = _read_json_dict(config_path)
        if not isinstance(cfg, dict) or not cfg:
            raise HTTPException(status_code=404, detail="node instance not found")
        type_id = str(cfg.get("type_id") or "").strip()
        actor = self.core.access_api.message_access_metadata(request)
        selected_skills = read_skill_selection(message)
        validate_skill_selection(selected_skills, type_id=type_id, access_role=actor["_access_role"])
        session_id = (payload or {}).get("session_id")
        if session_id is not None and new_session_title is not None:
            raise ValueError("cannot specify both session_id and new_session_title")
        if session_id is not None:
            if not has_owner_access(request):
                raise HTTPException(403, "node sessions require owner access")
            if type_id not in SESSION_NODE_TYPES or not isinstance(session_id, str) or not session_id:
                raise HTTPException(422, "invalid session target for this node")
        config_trigger_message = self._resolve_config_trigger_message(type_id, cfg, text_full)
        if config_trigger_message is not None:
            message = build_text_envelope(str(config_trigger_message), role="user")
            text_full = envelope_text(message).strip()
            text_preview = envelope_preview(message)

        state = parse_node_state(cfg.get("state"))
        if state == "stop":
            self.graph_runtime._log_graph_event(
                safe_graph_id,
                "emit_rejected",
                trace_id=trace_id,
                from_id=safe_from_id,
                reason="node_stopped",
            )
            raise HTTPException(status_code=409, detail="node is stopped")

        item = {
            "payload": message,
            "depth": 0,
            "visited": [],
            "trace_id": trace_id,
            "request_id": trace_id,
            "from": safe_from_id,
            "source": "emit",
            "_runtime_owner_id": getattr(self.core, "runtime_owner_id", ""),
            **actor,
        }
        if delivery_chain:
            item["runtime_event_delivery_chain"] = delivery_chain
        from src.node_storage.node_message_delivery import prepare_queued_message
        prepare_queued_message(item)
        if session_id is not None:
            item["session_id"] = session_id
        try:
            if selected_skills:
                self.core.node_ops.validate_node_skill_selection(
                    selected_skills, {**cfg, "graph_id": safe_graph_id}, message, config_path, session_id or "",
                )
            _append_node_pending(config_path, item, new_session_title=new_session_title)
            admission_ms = round((time.perf_counter() - admitted_from) * 1000, 3)
        except SessionNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except (SessionArchived, NodeDeletingError) as exc:
            raise HTTPException(409, str(exc)) from exc
        if (request is not None and has_owner_access(request) and not delivery_chain
                and new_session_title is None and config_trigger_message is None
                and type_id in SESSION_NODE_TYPES):
            offer_teaching(safe_graph_id, session_directory(config_path, session_id_for_item(item)),
                           trace_id, message)
        self.graph_runtime._ensure_graph_runner(safe_graph_id)
        if new_session_title is not None and "session_id" in item:
            self.core.graph_events.publish(safe_graph_id, {
                "event": "node_session_enqueued", "node_instance_id": safe_from_id, "session_id": item["session_id"],
            })
        # Pending content is not conversation history until claimed for delivery.
        live_store, live_key = live_target(self.core, safe_from_id, session_id_for_item(item))
        live_store.publish_event(
            safe_graph_id,
            live_key,
            'node_input',
            {'type': 'node_input', 'text': text_full or text_preview},
            trace_id=trace_id,
        )
        self.graph_runtime._wake_graph_runner(safe_graph_id)
        self.graph_runtime._log_graph_event(
            safe_graph_id,
            "emit_enqueued",
            trace_id=trace_id,
            from_id=safe_from_id,
            session_id=session_id_for_item(item),
            message_id=item["queue_id"],
            at_epoch_ms=item["_enqueued_at_epoch_ms"],
            admission_ms=admission_ms,
            input_preview=_preview_text(text_preview),
        )
        result = {"ok": True, "queued": True, "trace_id": trace_id, "request_id": trace_id}
        if new_session_title is not None and "session_id" in item:
            result["session_id"] = item["session_id"]
        if session_id:
            session = read_session(config_path, session_id)
            if session.get("title_source") == "automatic":
                result["session_title"] = session["title"]
        return result

__all__ = ["GraphApiDomain"]
