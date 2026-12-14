"""Read-only file access with explicit conversation workspace context."""

import mimetypes
import os
from types import SimpleNamespace

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse

from src.runtime_context.agent_environment_context import resolve_agent_model_workspace_path
from .request_access import is_local_desktop_request
from src.node_storage.runtime_paths import _get_graphs_dir
from src.node_storage.node_session_drafts import DRAFT_FILENAME

TEXT_EXTENSIONS = {
    '.md', '.markdown', '.txt', '.log', '.json', '.jsonl', '.yaml', '.yml', '.toml',
    '.ini', '.cfg', '.conf', '.csv', '.tsv', '.py', '.js', '.ts', '.jsx', '.tsx',
    '.vue', '.css', '.scss', '.html', '.xml', '.c', '.h', '.cpp', '.hpp', '.cs',
    '.rs', '.go', '.java', '.sql', '.sh', '.ps1', '.bat', '.diff', '.patch',
}


class FileReadApiMixin:
    @staticmethod
    def _public_file_path(path: str) -> str:
        if DRAFT_FILENAME in os.path.basename(path).casefold() or DRAFT_FILENAME in os.path.basename(os.path.realpath(path)).casefold():
            raise HTTPException(status_code=404, detail="File not found")
        return path

    def _resolve_read_path(self, path: str, node_id: str, graph_id: str, request: Request) -> str:
        if path.startswith('/memories/'):
            root = os.path.abspath(_get_graphs_dir())
            resolved = os.path.abspath(os.path.join(root, path[len('/memories/'):]))
            if os.path.commonpath([root, resolved]) != root:
                raise HTTPException(status_code=400, detail='Invalid memories URL')
            parts = os.path.relpath(resolved, root).split(os.sep)
            private_stores = {name + suffix for name in ('groups.sqlite3', 'cron.sqlite3')
                              for suffix in ('', '-wal', '-shm', '-journal')}
            if any(part.lower() in private_stores for part in parts):
                raise HTTPException(status_code=404, detail='File not found')
            self.core.graph_api.require_graph_visible(parts[0], request)
            if len(parts) > 1 and os.path.isfile(os.path.join(root, *parts[:2], 'config.json')):
                self.core.node_ops.require_node_visible(parts[1], parts[0], request)
            return self._public_file_path(resolved)
        if not node_id:
            if graph_id:
                raise HTTPException(status_code=400, detail="node_id is required with graph_id")
            return self._resolve_file_api_path(path)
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
            return self._public_file_path(os.path.abspath(raw_path))
        try:
            root = resolve_agent_model_workspace_path(SimpleNamespace(
                _agentpark_graph_id=graph_id, config=config,
            ))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return self._public_file_path(os.path.abspath(os.path.join(root, raw_path)))

    def read_file(self, path: str, node_id: str = "", graph_id: str = "", request: Request = None):
        resolved_path = self._resolve_read_path(path, node_id, graph_id, request)
        if not resolved_path or not os.path.exists(resolved_path):
            raise HTTPException(status_code=404, detail=f"File not found: {resolved_path or path}")
        if not os.path.isfile(resolved_path):
            raise HTTPException(status_code=400, detail="Not a file")
        try:
            max_size = 1024 * 1024
            with open(resolved_path, "r", encoding="utf-8", errors="replace") as source:
                content = source.read(max_size)
                if source.read(1):
                    content += "\n\n... (File truncated due to size limit) ..."
            return {"content": content, "path": resolved_path}
        except OSError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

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
            result['content'] = self.read_file(resolved)['content']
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
