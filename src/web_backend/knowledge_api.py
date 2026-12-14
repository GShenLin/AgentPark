from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from src.knowledge.contracts import LibraryConfig, LibraryRename, LibraryUpdate, Operation, SearchRequest
from src.knowledge.database import Database
from src.knowledge.embedding import EmbeddingError
from src.knowledge.retrieval import read_chunk, search
from src.knowledge.service import KnowledgeService
from src.knowledge.node_access import library_options
from src.knowledge.merge import LibraryMerge, MergeRequest
from src.node_storage import runtime_paths
from .knowledge_node_notes import knowledge_node_notes
from .request_access import has_owner_access


def register_knowledge_routes(app, service: KnowledgeService):
    def owner(request: Request):
        if not has_owner_access(request):
            raise HTTPException(403, "Knowledge 管理和资料读取需要工作区所有者权限")

    router = APIRouter(prefix="/api/knowledge", dependencies=[Depends(owner)])

    def translate(call):
        try:
            return call()
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except EmbeddingError as exc:
            raise HTTPException(502, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get("")
    def libraries():
        def list_with_notes():
            result = service.list()
            notes = knowledge_node_notes(Path(runtime_paths._get_graphs_dir()))
            for library in result["libraries"]:
                if library["id"] in notes:
                    library["node_note"] = notes[library["id"]]
            return result
        return translate(list_with_notes)

    @router.get("/options")
    def selection_options():
        return {"options": library_options(service.catalog.workspace)}

    @router.post("")
    def create(payload: LibraryConfig):
        return translate(lambda: service.catalog.create(payload))

    @router.post('/merge/preview')
    def merge_preview(payload: MergeRequest):
        return translate(lambda: LibraryMerge(service.catalog).preview(payload))

    @router.post('/merge')
    def merge(payload: MergeRequest):
        def commit():
            result = LibraryMerge(service.catalog).commit(payload)
            service.start()
            return result
        return translate(commit)

    @router.post('/{key}/default-index')
    def default_index(key: str):
        return translate(lambda: service.set_default(key))

    @router.put("/{key}")
    def update(key: str, payload: LibraryUpdate):
        return translate(lambda: service.update(key, payload))

    @router.patch("/{key}/name")
    def rename(key: str, payload: LibraryRename):
        return translate(lambda: service.rename(key, payload.name))

    @router.delete("/{key}")
    def delete(key: str):
        return translate(lambda: service.delete(key))

    @router.post("/{key}/test")
    def test_embedding(key: str):
        return translate(lambda: service.test_embedding(key))

    @router.post("/{key}/operations")
    def operation(key: str, payload: Operation):
        return translate(lambda: service.operate(key, payload.action))

    @router.get("/{key}/documents")
    def documents(key: str, after: int = Query(0, ge=0), state: str = "", limit: int = Query(50, ge=1, le=100)):
        if state not in {"", "pending", "parsing", "embedding", "ready", "error"}:
            raise HTTPException(400, "invalid document state")
        return translate(lambda: service.catalog.with_index_lock(key, lambda: service.store(key).documents(after, state, limit)))

    @router.post("/{key}/search")
    def retrieve(key: str, payload: SearchRequest):
        def retrieve_snapshot(config, directory):
            store = Database(directory)
            if store.path.exists():
                store.initialize()
            return search(store, config, **payload.model_dump(), workspace=service.catalog.workspace)
        return translate(lambda: service.catalog.read_index(key, retrieve_snapshot))

    @router.get("/{key}/chunks/{chunk_id}")
    def chunk(key: str, chunk_id: int):
        return translate(lambda: service.catalog.with_index_lock(key, lambda: read_chunk(service.store(key), chunk_id)))

    app.include_router(router)
