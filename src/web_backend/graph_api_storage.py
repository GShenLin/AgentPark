from __future__ import annotations

import json
import os
import shutil
import threading
import time
from src.knowledge.ownership import FILENAME as OWNERSHIP_MARKER, LOCK_FILENAME
from datetime import datetime

from fastapi import Request

from ..workspace_settings import read_startup_graph_settings, save_startup_graph_settings

from src.node_storage.graph_config_file import read_graph_config, write_graph_config
from .graph_runtime_registry import GraphConfigReadError
from src.node_storage import runtime_paths
from .deletion_undo_store import deletion_undo_store
from .node_deletion import NodeDeletionBlocked, delete_node_directory
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from src.node_storage.pending_message_store import PENDING_MESSAGES_FILENAME
from .request_access import has_owner_access
from .service_host import HostBoundService
from .shared import HTTPException

PROTECTED_GRAPH_IDS = {"default", "companion"}


def _is_protected_graph_id(graph_id: object) -> bool:
    return str(graph_id or "").strip().lower() in PROTECTED_GRAPH_IDS


def _graph_list_item(
    graph_id: str,
    name: str,
    updated_at: str | None,
    *,
    private: bool,
    visibility_editable: bool,
) -> dict:
    protected = _is_protected_graph_id(graph_id)
    return {
        "id": graph_id,
        "name": name,
        "updated_at": updated_at,
        "readonly": protected,
        "deletable": not protected,
        "editable": True,
        "private": private,
        "visibility_editable": visibility_editable,
    }


class GraphApiStorage(HostBoundService):
    def list_graphs(self, request: Request = None):
        graphs_dir = runtime_paths._get_graphs_dir()
        graphs = []
        local_request = has_owner_access(request)
        shared = getattr(getattr(request, "state", None), "shared_graph_ids", None)
        if not os.path.isdir(graphs_dir):
            if shared and "default" not in shared:
                return {"graphs": []}
            graphs.append(
                _graph_list_item(
                    "default", "default", None, private=False, visibility_editable=local_request
                )
            )
            return {"graphs": graphs}

        default_config = os.path.join(graphs_dir, "default", "config.json")
        default_updated = None
        default_name = "default"
        default_private = False
        if os.path.exists(default_config):
            try:
                default_updated = datetime.fromtimestamp(os.path.getmtime(default_config)).strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                default_updated = None
            try:
                payload = read_graph_config(default_config)
            except GraphConfigReadError as exc:
                raise HTTPException(status_code=500, detail=str(exc))
            if payload.get("name"):
                default_name = str(payload.get("name"))
            default_private = payload.get("private") is True
        if (not shared or "default" in shared) and (local_request or not default_private):
            graphs.append(
                _graph_list_item(
                    "default",
                    default_name,
                    default_updated,
                    private=default_private,
                    visibility_editable=local_request,
                )
            )

        for entry in os.listdir(graphs_dir):
            if entry in {"agents", "default"} or (shared and entry not in shared):
                continue
            graph_dir = os.path.join(graphs_dir, entry)
            if not os.path.isdir(graph_dir):
                continue
            config_path = os.path.join(graph_dir, "config.json")
            if not os.path.exists(config_path):
                continue
            name = entry
            try:
                payload = read_graph_config(config_path)
            except GraphConfigReadError as exc:
                raise HTTPException(status_code=500, detail=str(exc))
            if payload.get("name"):
                name = str(payload.get("name"))
            private = payload.get("private") is True
            if private and not local_request:
                continue
            updated_at = None
            try:
                updated_at = datetime.fromtimestamp(os.path.getmtime(config_path)).strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                updated_at = None
            graphs.append(
                _graph_list_item(
                    entry,
                    name,
                    updated_at,
                    private=private,
                    visibility_editable=local_request,
                )
            )
        graphs.sort(key=lambda item: item["name"].lower())
        return {"graphs": graphs}

    def _copy_graph_artifacts(self, source_graph_id: str, graph_dir: str, target_graph_id: str) -> None:
        source_dir = os.path.join(runtime_paths._get_graphs_dir(), source_graph_id)
        if not os.path.isdir(source_dir):
            return
        for entry in os.listdir(source_dir):
            if (
                entry in {"config.json", "runner.events.jsonl", "runtime.events.jsonl", ".layout.lock", OWNERSHIP_MARKER, LOCK_FILENAME}
                or entry.startswith("runner.events.jsonl.")
                or entry.startswith("runtime.events.jsonl.")
            ):
                continue
            src_path = os.path.join(source_dir, entry)
            dst_path = os.path.join(graph_dir, entry)
            try:
                if os.path.isdir(src_path):
                    if os.path.exists(dst_path):
                        shutil.rmtree(dst_path)
                    from src.knowledge.deposit_marker import FILENAME as deposit_marker
                    shutil.copytree(src_path, dst_path, ignore=shutil.ignore_patterns(deposit_marker, OWNERSHIP_MARKER, LOCK_FILENAME, PENDING_MESSAGES_FILENAME))
                    self._retarget_copied_node_config(dst_path, entry, target_graph_id)
                elif os.path.isfile(src_path):
                    shutil.copy2(src_path, dst_path)
            except Exception:
                pass

    def _retarget_copied_node_config(self, node_dir: str, node_id: str, target_graph_id: str) -> None:
        config_path = os.path.join(node_dir, "config.json")
        if not os.path.exists(config_path):
            return
        try:
            with open(config_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            if not isinstance(payload, dict):
                return
            payload["node_id"] = str(node_id)
            payload["graph_id"] = str(target_graph_id)
            write_graph_config(config_path, payload)
        except Exception:
            pass

    def delete_graph(
        self,
        graph_id: str,
        wait_timeout_seconds: float = 10.0,
        request: Request = None,
    ):
        safe_id = self.graph_runtime._sanitize_graph_id(graph_id)
        if not safe_id:
            raise HTTPException(status_code=400, detail="invalid graph id")
        self.require_graph_visible(safe_id, request)
        if _is_protected_graph_id(safe_id):
            raise HTTPException(status_code=403, detail=f"protected graph cannot be deleted: {safe_id}")
        startup = read_startup_graph_settings()
        startup_was_selected = self.graph_runtime._sanitize_graph_id(startup.get("graph_id")) == safe_id
        undo_entry = deletion_undo_store.begin(
            "delete_graph",
            {
                "graph_id": safe_id,
                "startup_was_selected": startup_was_selected,
                "startup_graph_name": str(startup.get("graph_name") or safe_id),
            },
        )
        removed_event_rules: dict = {}
        try:
            event_cleanup = self.core.runtime_events.remove_source_rules(safe_id)
            removed_event_rules = dict(event_cleanup.get("removed_rules") or {})
            if undo_entry is not None and removed_event_rules:
                deletion_undo_store.write_json(undo_entry, "runtime-event-rules.json", removed_event_rules)
        except Exception as exc:
            deletion_undo_store.discard(undo_entry)
            raise HTTPException(status_code=500, detail=f"failed to remove graph event config: {str(exc)}") from exc
        self.graph_runtime._unregister_scheduled_graph(safe_id)

        graphs_dir = os.path.abspath(runtime_paths._get_graphs_dir())
        graph_dir = os.path.abspath(os.path.join(graphs_dir, safe_id))
        try:
            common = os.path.commonpath([graphs_dir, graph_dir])
        except Exception:
            common = ""
        if common != graphs_dir or graph_dir == graphs_dir:
            raise HTTPException(status_code=400, detail="invalid graph path")

        self._stop_graph_runner_for_delete(safe_id, wait_timeout_seconds)

        deleted = False
        if os.path.exists(graph_dir):
            if not os.path.isdir(graph_dir):
                raise HTTPException(status_code=400, detail="graph path is not a directory")
            try:
                self._delete_graph_node_directories(
                    safe_id,
                    graph_dir,
                    wait_timeout_seconds,
                    preserve_directories=undo_entry is not None,
                )
                if undo_entry is not None:
                    deletion_undo_store.archive_directory(undo_entry, graph_dir, "graph")
                else:
                    shutil.rmtree(graph_dir)
                deleted = True
            except NodeDeletionBlocked as exc:
                if removed_event_rules:
                    self.core.runtime_events.restore_source_rules(removed_event_rules)
                deletion_undo_store.discard(undo_entry)
                self.graph_runtime._register_all_scheduled_nodes(force_rebuild=True)
                raise HTTPException(status_code=409, detail=f"graph deletion is blocked: {str(exc)}")
            except Exception as exc:
                if undo_entry is not None:
                    archived_graph = os.path.join(str(undo_entry["temp_dir"]), "graph")
                    if os.path.exists(archived_graph) and not os.path.exists(graph_dir):
                        os.makedirs(os.path.dirname(graph_dir), exist_ok=True)
                        os.replace(archived_graph, graph_dir)
                deletion_undo_store.discard(undo_entry)
                self.graph_runtime._register_all_scheduled_nodes(force_rebuild=True)
                if removed_event_rules:
                    self.core.runtime_events.restore_source_rules(removed_event_rules)
                raise HTTPException(status_code=500, detail=str(exc))

        try:
            self._reset_startup_graph_after_delete(safe_id)
            undo_token = deletion_undo_store.commit(undo_entry) if undo_entry is not None and deleted else ""
            if hasattr(self.core, "graph_events"):
                self.core.graph_events.evict_graph(safe_id)
            if hasattr(self.core, "node_live_event_publisher"):
                self.core.node_live_event_publisher.evict(safe_id)
        except Exception:
            if undo_entry is not None:
                archived_graph = os.path.join(str(undo_entry["temp_dir"]), "graph")
                if os.path.exists(archived_graph) and not os.path.exists(graph_dir):
                    os.makedirs(os.path.dirname(graph_dir), exist_ok=True)
                    os.replace(archived_graph, graph_dir)
                deletion_undo_store.discard(undo_entry)
            self.graph_runtime._register_all_scheduled_nodes(force_rebuild=True)
            if removed_event_rules:
                self.core.runtime_events.restore_source_rules(removed_event_rules)
            raise
        return {
            "ok": True,
            "graph_id": safe_id,
            "deleted": deleted,
            "undo_token": undo_token or None,
            "removed_event_handlers": int(event_cleanup.get("removed_handlers") or 0),
        }

    def _reset_startup_graph_after_delete(self, deleted_graph_id: str) -> None:
        try:
            startup = read_startup_graph_settings()
            startup_graph_id = self.graph_runtime._sanitize_graph_id(startup.get("graph_id"))
            if startup_graph_id != deleted_graph_id:
                return
            save_startup_graph_settings(self.default_graph_id, self.default_graph_id)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"failed to reset startup graph after delete: {exc}") from exc

    def _stop_graph_runner_for_delete(self, graph_id: str, wait_timeout_seconds: float) -> None:
        safe_id = self.graph_runtime._sanitize_graph_id(graph_id)
        with self.graph_runners_lock:
            existing = self.graph_runners.get(safe_id)
            stop_event = self.graph_runtime._runner_stop_event(existing)
            wake_event = self.graph_runtime._runner_wake_signal(existing)

        if isinstance(stop_event, threading.Event):
            stop_event.set()
        if hasattr(wake_event, "set"):
            wake_event.set()

        deadline = max(0.0, float(wait_timeout_seconds or 0.0))
        stop_at = time.monotonic() + deadline
        while True:
            threads = self.graph_runtime._runner_threads(existing)
            live_threads = [
                thread for thread in threads if isinstance(thread, threading.Thread) and thread.is_alive()
            ]
            if not live_threads:
                break
            for thread in live_threads:
                remaining = max(0.0, stop_at - time.monotonic()) if deadline > 0 else 0.0
                thread.join(timeout=remaining)
            if any(thread.is_alive() for thread in live_threads):
                raise HTTPException(status_code=409, detail="graph deletion is blocked: graph runner did not stop")
        with self.graph_runners_lock:
            if self.graph_runners.get(safe_id) is existing:
                self.graph_runners.pop(safe_id, None)

    def _delete_graph_node_directories(
        self,
        graph_id: str,
        graph_dir: str,
        wait_timeout_seconds: float,
        *,
        preserve_directories: bool = False,
    ) -> None:
        memory_root = runtime_paths._get_graphs_dir()
        for entry in sorted(os.listdir(graph_dir)):
            node_dir = os.path.join(graph_dir, entry)
            if not os.path.isdir(node_dir):
                continue
            config_path = os.path.join(node_dir, "config.json")
            if not os.path.exists(config_path):
                continue
            delete_node_directory(
                core=self.core,
                graph_runtime=self.graph_runtime,
                graph_id=graph_id,
                node_id=entry,
                node_dir=node_dir,
                memory_root=memory_root,
                wait_timeout_seconds=wait_timeout_seconds,
                archive_directory=(lambda _source: None) if preserve_directories else None,
            )
            runtime_state_memory_store.clear(config_path)


__all__ = ["GraphApiStorage"]
