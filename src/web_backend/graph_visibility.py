from __future__ import annotations

import os
from collections import OrderedDict
from threading import Lock

from fastapi import Request

from src.node_storage import runtime_paths
from src.node_storage.graph_config_file import read_graph_config, write_graph_config
from .graph_runtime_registry import GraphConfigReadError
from src.node_storage.graph_layout_lock import graph_layout_lock
from .request_access import has_owner_access
from .service_host import HostBoundService
from .shared import HTTPException


_GRAPH_PRIVACY_CACHE_MAX = 256
_GRAPH_PRIVACY_CACHE: OrderedDict[str, tuple[int, int, int, bool]] = OrderedDict()
_GRAPH_PRIVACY_LOCK = Lock()


def _cached_graph_is_private(config_path: str) -> bool:
    norm = os.path.normcase(os.path.abspath(config_path))
    try:
        st = os.stat(config_path)
    except FileNotFoundError:
        with _GRAPH_PRIVACY_LOCK:
            _GRAPH_PRIVACY_CACHE.pop(norm, None)
        return False
    sig = (st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    with _GRAPH_PRIVACY_LOCK:
        cached = _GRAPH_PRIVACY_CACHE.get(norm)
        if cached is not None and cached[:3] == sig:
            _GRAPH_PRIVACY_CACHE.move_to_end(norm)
            return cached[3]
    try:
        is_private = read_graph_config(config_path).get("private") is True
    except GraphConfigReadError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    with _GRAPH_PRIVACY_LOCK:
        _GRAPH_PRIVACY_CACHE[norm] = (*sig, is_private)
        _GRAPH_PRIVACY_CACHE.move_to_end(norm)
        if len(_GRAPH_PRIVACY_CACHE) > _GRAPH_PRIVACY_CACHE_MAX:
            _GRAPH_PRIVACY_CACHE.popitem(last=False)
    return is_private


def _invalidate_graph_privacy(config_path: str) -> None:
    norm = os.path.normcase(os.path.abspath(config_path))
    with _GRAPH_PRIVACY_LOCK:
        _GRAPH_PRIVACY_CACHE.pop(norm, None)


class GraphVisibilityService(HostBoundService):
    def _graph_config_path(self, graph_id: str) -> str:
        return os.path.join(runtime_paths._get_graphs_dir(), graph_id, "config.json")

    def _graph_is_private(self, graph_id: str) -> bool:
        config_path = self._graph_config_path(graph_id)
        return _cached_graph_is_private(config_path)

    def require_graph_visible(self, graph_id: str, request: Request | None = None) -> None:
        safe_id = self.graph_runtime._sanitize_graph_id(graph_id)
        shared = getattr(getattr(request, "state", None), "shared_graph_ids", None)
        if shared and safe_id not in shared:
            raise HTTPException(status_code=404, detail="graph not found")
        if has_owner_access(request):
            return
        if self._graph_is_private(safe_id):
            raise HTTPException(status_code=404, detail="graph not found")

    def set_graph_visibility(self, graph_id: str, payload: dict, request: Request = None):
        safe_id = self.graph_runtime._sanitize_graph_id(graph_id)
        if not safe_id:
            raise HTTPException(status_code=400, detail="invalid graph id")
        if not has_owner_access(request):
            raise HTTPException(status_code=403, detail="graph visibility can only be changed from a local client")
        private = (payload or {}).get("private")
        if not isinstance(private, bool):
            raise HTTPException(status_code=400, detail="private must be a boolean")

        config_path = self._graph_config_path(safe_id)
        if not os.path.exists(config_path) and safe_id != "default":
            raise HTTPException(status_code=404, detail="graph not found")
        with graph_layout_lock(os.path.dirname(config_path)):
            if os.path.exists(config_path):
                try:
                    graph = read_graph_config(config_path)
                except GraphConfigReadError as exc:
                    raise HTTPException(status_code=500, detail=str(exc)) from exc
            elif safe_id == "default":
                graph = {"id": "default", "name": "default", "working_path": "", "output_routes": {}}
            else:
                raise HTTPException(status_code=404, detail="graph not found")

            graph["private"] = private
            os.makedirs(os.path.dirname(config_path), exist_ok=True)
            try:
                write_graph_config(config_path, graph)
            except Exception as exc:
                raise HTTPException(status_code=500, detail=str(exc)) from exc
            _invalidate_graph_privacy(config_path)
        return {"ok": True, "graph_id": safe_id, "private": private}


__all__ = ["GraphVisibilityService"]
