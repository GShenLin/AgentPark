"""Read-only file access with explicit conversation workspace context."""

import mimetypes
import os
from types import SimpleNamespace

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse

from src.node_storage.node_session_drafts import DRAFT_FILENAME
from src.node_storage.node_session_store import SessionNotFound, read_session
from src.node_storage.runtime_paths import _get_graphs_dir, _get_runtime_root, _get_uploads_dir
from src.runtime_context.agent_environment_context import resolve_agent_model_workspace_path
from src.workspace_settings import get_workspace_root
from .request_access import has_owner_access, is_local_desktop_request

TEXT_EXTENSIONS = {
    '.md', '.markdown', '.txt', '.log', '.json', '.jsonl', '.yaml', '.yml', '.toml',
    '.ini', '.cfg', '.conf', '.csv', '.tsv', '.py', '.js', '.ts', '.jsx', '.tsx',
    '.vue', '.css', '.scss', '.html', '.xml', '.c', '.h', '.cpp', '.hpp', '.cs',
    '.rs', '.go', '.java', '.sql', '.sh', '.ps1', '.bat', '.diff', '.patch',
}
PRIVATE_MEMORY_STORES = frozenset(
    name + suffix
    for name in ('groups.sqlite3', 'cron.sqlite3')
    for suffix in ('', '-wal', '-shm', '-journal')
)
BLOCKED_INTERNAL_DIRS = ('.auth', '.runtime', 'config')


def _is_within_directory(target: str, root: str) -> bool:
    if not target or not root:
        return False
    real_target = os.path.realpath(target)
    real_root = os.path.realpath(root)
    try:
        return os.path.normcase(os.path.commonpath([real_root, real_target])) == os.path.normcase(real_root)
    except ValueError:
        return False


def _is_scoped_file_request(request: Request | None) -> bool:
    state = getattr(request, "state", None)
    if state is None:
        return False
    if getattr(state, "paired_peer", False) or getattr(state, "device_read_only", False):
        return True
    if getattr(state, "shared_graph_ids", None):
        return True
    return bool(getattr(state, "workspace_account_selected", False) and not has_owner_access(request))


def _is_blocked_internal_path(target: str) -> bool:
    for root in {_get_runtime_root(), get_workspace_root()}:
        if not root:
            continue
        for dirname in BLOCKED_INTERNAL_DIRS:
            if _is_within_directory(target, os.path.join(root, dirname)):
                return True
    return False


class FileReadApiMixin:
    @staticmethod
    def _public_file_path(path: str) -> str:
        if DRAFT_FILENAME in os.path.basename(path).casefold() or DRAFT_FILENAME in os.path.basename(os.path.realpath(path)).casefold():
            raise HTTPException(status_code=404, detail="File not found")
        return path

    def _authorize_memories_path(self, resolved: str, request: Request | None) -> str:
        root = os.path.realpath(_get_graphs_dir())
        real_resolved = os.path.realpath(resolved)
        if not _is_within_directory(real_resolved, root):
            raise HTTPException(status_code=400, detail='Invalid memories URL')
        rel = os.path.relpath(real_resolved, root)
        parts = [] if rel == '.' else rel.split(os.sep)
        if not parts:
            raise HTTPException(status_code=400, detail='Invalid memories URL')
        if any(part.lower() in PRIVATE_MEMORY_STORES for part in parts):
            raise HTTPException(status_code=404, detail='File not found')
        if _is_within_directory(real_resolved, _get_uploads_dir()):
            return self._public_file_path(resolved)
        self.core.graph_api.require_graph_visible(parts[0], request)
        node_config = os.path.join(root, *parts[:2], 'config.json') if len(parts) > 1 else ''
        if node_config and os.path.isfile(node_config):
            self.core.node_ops.require_node_visible(parts[1], parts[0], request)
            if len(parts) >= 3 and parts[2].lower() == 'sessions' and not has_owner_access(request):
                if len(parts) < 5:
                    raise HTTPException(status_code=404, detail='File not found')
                try:
                    session_doc = read_session(node_config, parts[3])
                except SessionNotFound as exc:
                    raise HTTPException(status_code=404, detail='File not found') from exc
                if 'group_chat_id' in session_doc:
                    raise HTTPException(status_code=404, detail='File not found')
        return self._public_file_path(resolved)

    def _authorize_scoped_node_file(
        self,
        resolved: str,
        graph_id: str,
        config: dict,
        request: Request | None,
        *,
        workspace_root: str | None = None,
    ) -> str:
        if _is_blocked_internal_path(resolved):
            raise HTTPException(status_code=403, detail="This file is not shared with this device.")
        if _is_within_directory(resolved, _get_graphs_dir()):
            return self._authorize_memories_path(resolved, request)
        if workspace_root is None:
            try:
                workspace_root = resolve_agent_model_workspace_path(SimpleNamespace(
                    _agentpark_graph_id=graph_id, config=config,
                ))
            except ValueError as exc:
                raise HTTPException(status_code=403, detail="This file is not shared with this device.") from exc
        if _is_within_directory(resolved, workspace_root):
            return self._public_file_path(resolved)
        raise HTTPException(status_code=403, detail="This file is not shared with this device.")

    def _resolve_read_path(self, path: str, node_id: str, graph_id: str, request: Request) -> str:
        scoped = _is_scoped_file_request(request)
        if path.startswith('/memories/'):
            root = os.path.abspath(_get_graphs_dir())
            resolved = os.path.abspath(os.path.join(root, path[len('/memories/'):]))
            return self._authorize_memories_path(resolved, request)
        if not node_id:
            if graph_id:
                raise HTTPException(status_code=400, detail="node_id is required with graph_id")
            resolved = self._resolve_file_api_path(path)
            if scoped:
                if not resolved or _is_blocked_internal_path(resolved):
                    raise HTTPException(status_code=403, detail="This file is not shared with this device.")
                if _is_within_directory(resolved, _get_graphs_dir()):
                    return self._authorize_memories_path(resolved, request)
                raise HTTPException(status_code=403, detail="This file is not shared with this device.")
            return resolved
        if not graph_id:
            raise HTTPException(status_code=400, detail="graph_id is required with node_id")

        result = self.core.node_ops.get_node_instance_config(node_id, graph_id, request=request)
        config = result["node"]
        if config.get("remote_enabled"):
            raise HTTPException(status_code=400, detail="Remote node files cannot be read from the server filesystem")
        raw_path = self._normalize_local_path(path.strip())
        if not raw_path:
            raise HTTPException(status_code=400, detail="path is required")
        if os.path.isabs(raw_path):
            resolved = os.path.abspath(raw_path)
            if scoped:
                return self._authorize_scoped_node_file(resolved, graph_id, config, request)
            return self._public_file_path(resolved)
        try:
            root = resolve_agent_model_workspace_path(SimpleNamespace(
                _agentpark_graph_id=graph_id, config=config,
            ))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        resolved = os.path.abspath(os.path.join(root, raw_path))
        if scoped:
            return self._authorize_scoped_node_file(resolved, graph_id, config, request, workspace_root=root)
        return self._public_file_path(resolved)

    @staticmethod
    def _read_text_file(resolved_path: str) -> str:
        try:
            max_size = 1024 * 1024
            with open(resolved_path, "r", encoding="utf-8", errors="replace") as source:
                content = source.read(max_size)
                if source.read(1):
                    content += "\n\n... (File truncated due to size limit) ..."
            return content
        except OSError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    def read_file(self, path: str, node_id: str = "", graph_id: str = "", request: Request = None):
        resolved_path = self._resolve_read_path(path, node_id, graph_id, request)
        if not resolved_path or not os.path.exists(resolved_path):
            raise HTTPException(status_code=404, detail=f"File not found: {resolved_path or path}")
        if not os.path.isfile(resolved_path):
            raise HTTPException(status_code=400, detail="Not a file")
        return {"content": self._read_text_file(resolved_path), "path": resolved_path}

    def preview_file(self, path: str, node_id: str = '', graph_id: str = '', request: Request = None):
        resolved = self._resolve_read_path(path, node_id, graph_id, request)
        if not resolved or not os.path.isfile(resolved):
            raise HTTPException(status_code=404, detail=f'File not found: {resolved or path}')
        mime = mimetypes.guess_type(resolved)[0] or 'application/octet-stream'
        kind = next((item for item in ('image', 'audio', 'video') if mime.startswith(item + '/')), '')
        if not kind:
            if mime == 'application/pdf':
                kind = 'pdf'
            elif mime.startswith('text/') or os.path.splitext(resolved)[1].lower() in TEXT_EXTENSIONS:
                kind = 'text'
            else:
                kind = 'download'
        result = {
            'path': resolved, 'kind': kind, 'mime': mime,
            'can_open_containing_folder': request is not None and is_local_desktop_request(request) and hasattr(os, 'startfile'),
        }
        if kind == 'text':
            result['content'] = self._read_text_file(resolved)
        return result

    def raw_file(self, path: str, download: bool = False, node_id: str = '', graph_id: str = '', request: Request = None):
        resolved_path = self._resolve_read_path(path, node_id, graph_id, request)
        if not resolved_path:
            raise HTTPException(status_code=400, detail="path is required")
        if not os.path.exists(resolved_path):
            raise HTTPException(status_code=404, detail="file not found")
        if not os.path.isfile(resolved_path):
            raise HTTPException(status_code=400, detail="path is not a file")

        media_type = mimetypes.guess_type(resolved_path)[0] or "application/octet-stream"
        if download:
            return FileResponse(resolved_path, media_type=media_type, filename=os.path.basename(resolved_path))
        return FileResponse(resolved_path, media_type=media_type)
