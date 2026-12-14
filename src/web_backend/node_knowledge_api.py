"""Owner-authorized chat deposits with original snapshots and persistent receipts."""
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request

from src.knowledge.deposit_marker import FILENAME, read_epoch
from src.knowledge.node_access import knowledge_scopes
from src.knowledge.ownership import owned_id
from src.message_protocol import envelope_text
from src.node_storage.node_config_service import node_config_service
from .node_knowledge_deposit import DepositRequest, NodeKnowledgeDeposit, read_turns
from .request_access import has_owner_access


def register_node_knowledge_routes(app, core):
    service = core.knowledge_service

    def owner(request: Request):
        if not has_owner_access(request):
            raise HTTPException(403, '聊天沉淀与知识资料读取需要工作区所有者权限')

    router = APIRouter(dependencies=[Depends(owner)], tags=['knowledge'])

    def node(graph_id, node_id, request):
        core.node_ops.require_node_visible(node_id, graph_id, request)
        graph, identity, path = core.node_ops._node_config_for_visibility(graph_id, node_id)
        config = node_config_service.read_strict(path)
        deposit = NodeKnowledgeDeposit(service.catalog.workspace, Path(path).parent, graph, identity)
        return deposit, config, path

    def translate(call):
        try:
            return call()
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get('/api/graphs/{graph_id}/nodes/{node_id}/knowledge-deposit')
    def preview(graph_id: str, node_id: str, request: Request, library_id: str = ''):
        deposit, config, _ = node(graph_id, node_id, request)
        def read():
            if library_id:
                service.catalog.get(library_id)
            scopes = knowledge_scopes(config.get('knowledge_ids', []), node_id=deposit.node_id,
                                      node_directory=deposit.directory)
            libraries = [{**item, 'mounted_from': [scope for scope, ids in scopes.items() if item['id'] in ids]}
                         for item in service.catalog.list()]
            own = owned_id(deposit.directory)
            libraries.sort(key=lambda item: (item['id'] != own, not bool(item['mounted_from']), item['name']))
            return {**deposit.preview(library_id, running=config.get('state') == 'working'),
                    'libraries': libraries, 'can_attach': config.get('type_id') == 'agent_node'}
        return translate(read)

    @router.post('/api/graphs/{graph_id}/nodes/{node_id}/knowledge-deposit')
    def save(graph_id: str, node_id: str, payload: DepositRequest, request: Request):
        deposit, config, path = node(graph_id, node_id, request)
        if payload.attach:
            core.access_api.require_developer(request)
        def commit():
            service.catalog.get(payload.library_id)
            if payload.attach and config.get('type_id') != 'agent_node':
                raise ValueError('此智能体不支持直接挂载 Knowledge；仍可将聊天保存到知识库')
            result = deposit.save(payload, running=config.get('state') == 'working')
            if payload.attach:
                def attach(current):
                    scopes = knowledge_scopes(current.get('knowledge_ids', []), node_id=deposit.node_id,
                                              node_directory=deposit.directory)
                    if not any(payload.library_id in ids for ids in scopes.values()):
                        current['knowledge_ids'] = [*scopes['node'], payload.library_id]
                node_config_service.update(path, attach)
            # Saving the source and marker does not depend on a live embedding service.
            # Pending sources survive restarts and the supervisor consumes them when idle.
            service.start()
            return {**result, 'index_status': service.status(payload.library_id)['status'],
                    'pending_index': service.application_sources.pending(payload.library_id)}
        return translate(commit)

    @router.get('/api/graphs/{graph_id}/nodes/{node_id}/knowledge-deposit/turns/{turn_id}')
    def turn_preview(graph_id: str, node_id: str, turn_id: str, request: Request):
        deposit, config, _ = node(graph_id, node_id, request)
        def read():
            turns, _ = read_turns(deposit.directory, running=config.get('state') == 'working')
            turn = next((item for item in turns if item['id'] == turn_id), None)
            if turn is None:
                raise KeyError('对话已不存在，请刷新范围')
            return {'text': '\n\n'.join(f"{record['role']} · {record['created_at']}\n{envelope_text(record)}"
                                        for record in turn['records'])}
        return translate(lambda: deposit.transaction(read))

    @router.get('/api/knowledge/{library_id}/application-sources')
    def sources(library_id: str):
        def read():
            service.catalog.get(library_id)
            return {'entries': service.application_sources.list(library_id)}
        return translate(read)

    @router.get('/api/knowledge/{library_id}/application-sources/{entry_id}')
    def source(library_id: str, entry_id: str, request: Request):
        def read():
            service.catalog.get(library_id)
            result = service.application_sources.get(library_id, entry_id)
            result['live_source'] = None
            # The epoch moves with the node directory, so rename/move retain provenance.
            from src.node_storage.runtime_paths import _get_graphs_dir
            session_id = result['provenance'].get('session_id', 'default')
            pattern = f'*/*/{FILENAME}' if session_id == 'default' else f'*/*/sessions/{session_id}/{FILENAME}'
            for marker in Path(_get_graphs_dir()).glob(pattern):
                directory = marker.parent
                node_dir = directory if session_id == 'default' else directory.parent.parent
                if not (node_dir / 'config.json').is_file() or read_epoch(directory) != result['epoch']:
                    continue
                graph_id, node_id = node_dir.parent.name, node_dir.name
                core.node_ops.require_node_visible(node_id, graph_id, request)
                current = NodeKnowledgeDeposit(service.catalog.workspace, directory, graph_id, node_id, session_id)
                def available():
                    if read_epoch(directory) != result['epoch']:
                        return False
                    turns, _ = read_turns(directory, running=False)
                    ids = {record['id'] for turn in turns for record in turn['records']}
                    return all(record['id'] in ids for record in result['provenance']['records'])
                if current.transaction(available):
                    result['live_source'] = {'graph_id': graph_id, 'node_id': node_id}
                break
            return result
        return translate(read)

    app.include_router(router)
