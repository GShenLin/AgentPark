"""Owner-only import boundary: select sources, review, atomically save originals."""
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.conversation_import import chatgpt, claude
from src.conversation_import.local_sources import NodeMemorySource, WorkBuddySource
from src.conversation_import.desktop_sources import CodexLocalSource, ClaudeCodeSource
from src.conversation_import.chatgpt_desktop import ChatGptDesktopSource
from src.conversation_import.chatgpt_desktop_connection import connection_status
from src.conversation_import.doubaowork import DoubaoWorkSource
from src.conversation_import.doubaowork_connection import connection_status as doubaowork_status
from src.providers.curl_types import CurlTransportError
from websockets.exceptions import WebSocketException
from src.conversation_import.staging import PreviewStore
from src.conversation_import.attachments import MAX_SELECTION_BYTES
from src.long_term_memory.contracts import encode
from src.conversation_import.store import ImportedConversations
from src.harness.registry import HARNESS_NODE_TYPES
from src.knowledge.deposit_marker import ensure_epoch
from src.long_term_memory.store import MemoryStore
from src.node_storage.node_config_service import node_config_service
from src.node_storage.node_memory_transaction import run_memory_transaction
from .request_access import has_owner_access


class Selection(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    source: Literal['agentpark', 'workbuddy', 'codex_local', 'claude_code', 'chatgpt', 'doubaowork', 'chatgpt_file', 'claude_file']
    ids: list[str] = Field(default_factory=list, max_length=50)
    source_graph: str = ''
    conversations: list[dict] = Field(default_factory=list, max_length=50)

    @model_validator(mode='after')
    def validate_selection(self):
        if self.source.endswith('_file'):
            if not self.conversations or self.ids or self.source_graph:
                raise ValueError('File selection requires conversations only')
        elif not self.ids or self.conversations or len(set(self.ids)) != len(self.ids):
            raise ValueError('Select unique source conversation IDs')
        if self.source == 'agentpark' and not self.source_graph:
            raise ValueError('Select a source graph')
        return self


class Commit(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    preview_id: str = Field(pattern=r'^[a-f0-9]{32}$')


@contextmanager
def errors():
    try:
        yield
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except (CurlTransportError, WebSocketException, OSError, TimeoutError) as exc:
        raise HTTPException(502, '会话来源连接失败：' + str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc


def register_conversation_import_routes(app, core):
    previews = PreviewStore()

    def owner(request: Request):
        if not has_owner_access(request):
            raise HTTPException(403, 'Conversation imports require workspace owner access')

    router = APIRouter(dependencies=[Depends(owner)], tags=['conversation-memory'])
    local_sources = {'workbuddy': WorkBuddySource, 'codex_local': CodexLocalSource,
                     'claude_code': ClaudeCodeSource, 'chatgpt': ChatGptDesktopSource,
                     'doubaowork': DoubaoWorkSource}

    def target(graph: str, node: str, request):
        core.node_ops.require_node_visible(node, graph, request)
        graph, node, path = core.node_ops._node_config_for_visibility(graph, node)
        config = node_config_service.read_strict(path)
        if config.get('type_id') not in {'agent_node', *HARNESS_NODE_TYPES}:
            raise ValueError('Conversation memory is supported by Agent and Harness nodes')
        return graph, node, Path(path).parent

    def locked(directory, operation):
        return run_memory_transaction(str(directory / 'memory.md'), str(directory / 'messages.jsonl'), operation)

    @router.get('/api/conversation-sources')
    def sources():
        return {'sources': [
            {'id': 'agentpark', 'available': True, 'mode': 'local'},
            {'id': 'workbuddy', 'available': (Path.home() / '.workbuddy' / 'workbuddy.db').is_file(), 'mode': 'local'},
            {'id': 'codex_local', 'available': (CodexLocalSource().root / 'state_5.sqlite').is_file(), 'mode': 'local'},
            {'id': 'claude_code', 'available': (Path.home() / '.claude' / 'projects').is_dir(), 'mode': 'local'},
            # Consumer App cloud history is distinct from local coding-runtime history.
            {'id': 'chatgpt', 'mode': 'desktop', **connection_status()},
            {'id': 'doubaowork', 'mode': 'desktop', **doubaowork_status()},
            {'id': 'claude', 'available': False, 'mode': 'desktop', 'reason': 'desktop_chat_adapter_required'},
            {'id': 'doubao', 'available': False, 'mode': 'desktop', 'reason': 'desktop_chat_adapter_required'},
            {'id': 'chatgpt_file', 'available': True, 'mode': 'file'},
            {'id': 'claude_file', 'available': True, 'mode': 'file'},
        ]}

    @router.get('/api/conversation-sources/{source_id}/conversations')
    def local_list(source_id: str):
        with errors():
            if source_id not in local_sources:
                raise ValueError('This source does not yet have a verified direct conversation reader')
            return {'conversations': local_sources[source_id]().list_conversations()}

    prefix = '/api/graphs/{graph_id}/nodes/{node_id}/conversation-imports'

    @router.get(prefix)
    def imported(graph_id: str, node_id: str, request: Request):
        with errors():
            graph, node, directory = target(graph_id, node_id, request)
            return locked(directory, lambda: {'conversations': ImportedConversations(
                MemoryStore(directory, graph, node)).list()})

    @router.post(prefix + '/preview')
    def preview(graph_id: str, node_id: str, payload: Selection, request: Request):
        with errors():
            graph, node, directory = target(graph_id, node_id, request)
            epoch = locked(directory, lambda: ensure_epoch(directory))
            if payload.source == 'agentpark':
                if payload.source_graph == graph and node in payload.ids:
                    raise ValueError('Source and target cannot be the same node')
                reader = NodeMemorySource(core, request)
                pending = (reader.read_node(payload.source_graph, identity) for identity in payload.ids)
            elif payload.source in local_sources:
                reader = local_sources[payload.source]()
                pending = (reader.read(identity) for identity in payload.ids)
            else:
                parser = chatgpt.parse_conversation if payload.source == 'chatgpt_file' else claude.parse_conversation
                pending = (parser(raw) for raw in payload.conversations)
            conversations, size = [], 0
            for item in pending:
                size += len(encode(item.raw).encode('utf-8')) + sum(len(asset.data) for asset in item.attachments)
                if size > MAX_SELECTION_BYTES:
                    raise ValueError('所选会话及附件超过 128 MiB，请减少选择；未执行部分导入')
                conversations.append(item)
            if len({item.source_id for item in conversations}) != len(conversations):
                raise ValueError('Selection contains duplicate conversations')
            key = previews.put((graph, node, epoch), conversations)
            return {'preview_id': key, 'conversations': [item.preview() for item in conversations],
                    'expires_in_seconds': 600}

    @router.post(prefix)
    def commit(graph_id: str, node_id: str, payload: Commit, request: Request):
        with errors():
            graph, node, directory = target(graph_id, node_id, request)
            def save():
                entry = previews.get(payload.preview_id, (graph, node, ensure_epoch(directory)))
                return ImportedConversations(MemoryStore(directory, graph, node)).save(list(entry.conversations))
            # Keep the preview for idempotent retry after a lost HTTP response.
            return locked(directory, save)

    @router.delete(prefix + '/preview/{preview_id}')
    def discard(graph_id: str, node_id: str, preview_id: str, request: Request):
        with errors():
            graph, node, directory = target(graph_id, node_id, request)
            previews.get(preview_id, (graph, node, ensure_epoch(directory)))
            previews.discard(preview_id)
            return {'ok': True}

    @router.get(prefix + '/{source_id}')
    def read(graph_id: str, node_id: str, source_id: str, request: Request, offset: int = 0):
        from src.long_term_memory.retrieval import MemoryReader
        with errors():
            graph, node, directory = target(graph_id, node_id, request)
            return locked(directory, lambda: MemoryReader(MemoryStore(directory, graph, node)).read(
                source_id, offset, 12000, True))

    app.include_router(router)
