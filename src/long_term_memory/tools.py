from __future__ import annotations

from .contracts import encode
from .retrieval import MemoryReader
from src.conversation_import.store import ImportedConversations


def _reader(agent) -> MemoryReader:
    reader = getattr(agent, "_agentpark_memory_reader", None)
    if not isinstance(reader, MemoryReader):
        raise ValueError("Node memory is not enabled or bound for this Agent.")
    return reader


def search_node_memory(query: str, limit: int = 10, offset: int = 0, agent=None):
    return encode(_reader(agent).search(query, limit, offset))


def memory_timeline(anchor_source_id: str, before: int = 3, after: int = 3, agent=None):
    return encode(_reader(agent).timeline(anchor_source_id, before=before, after=after))


def read_node_memory(
    source_id: str = "",
    offset: int = 0,
    limit: int = 6000,
    evidence: bool = False,
    source_ids: list[str] | None = None,
    agent=None,
):
    reader = _reader(agent)
    if source_ids is not None:
        return encode(reader.read_batch(source_ids, limit=limit, evidence=evidence))
    return encode(reader.read(source_id, offset, limit, evidence))


def add_node_memory_note(content: str, agent=None):
    reader = _reader(agent)
    if reader.write_circuit_open:
        return encode({
            "status": "circuit_open",
            "done": True,
            "error": "Memory write circuit breaker is open after repeated failures; stop retrying and answer the user.",
        })
    try:
        note_id = reader.store.add_note(content)
    except ValueError as exc:
        if reader.record_write_failure():
            return encode({
                "status": "circuit_open",
                "done": True,
                "error": f"{exc} (circuit breaker tripped; stop retrying and answer the user)",
            })
        raise
    return encode({"note_id": note_id, "status": "pending_consolidation"})


def forget_node_memory(source_id: str, agent=None):
    reader = _reader(agent)
    if reader.write_circuit_open:
        return encode({
            "status": "circuit_open",
            "done": True,
            "error": "Memory write circuit breaker is open after repeated failures; stop retrying and answer the user.",
        })
    try:
        reader.read(source_id)
    except ValueError as exc:
        if reader.record_write_failure():
            return encode({
                "status": "circuit_open",
                "done": True,
                "error": f"{exc} (circuit breaker tripped; stop retrying and answer the user)",
            })
        raise
    if not ImportedConversations(reader.store).forget(source_id):
        reader.store.forget_source(source_id)
    return encode({"status": "forgotten", "source_id": source_id})


declarations = [
    (forget_node_memory, "Only on an explicit user request to forget: exclude this exact source from future node memory. Original chat history remains.",
     {"source_id": {"type": "string", "pattern": "^[a-f0-9]{64}$"}}, ["source_id"]),
    (search_node_memory, "Search this node's extracted memories AND imported conversations using indexed hybrid BM25 + substring matching. Returns compact index hits with estimated token cost. No cross-node access.",
     {"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 20},
      "offset": {"type": "integer", "minimum": 0}}, ["query"]),
    (memory_timeline, "Inspect compact chronological neighboring memories around an exact 64-character hex anchor_source_id before loading full records.",
     {"anchor_source_id": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
      "before": {"type": "integer", "minimum": 0, "maximum": 10},
      "after": {"type": "integer", "minimum": 0, "maximum": 10}}, ["anchor_source_id"]),
    (read_node_memory, "Read one memory by exact 64-character hex source_id (or batch-read up to 20 via source_ids), WITHOUT the memory: prefix. Set evidence=true for original source records; paginate single reads with next_offset.",
     {"source_id": {"type": "string"},
      "source_ids": {"type": "array", "items": {"type": "string", "pattern": "^[a-f0-9]{64}$"}, "minItems": 1, "maxItems": 20},
      "offset": {"type": "integer", "minimum": 0},
      "limit": {"type": "integer", "minimum": 1, "maximum": 24000}, "evidence": {"type": "boolean"}}, []),
    (add_node_memory_note, "Only on an explicit user request to remember or correct: submit a node-local memory edit for consolidation.",
     {"content": {"type": "string"}}, ["content"]),
]

TOOL_BINDINGS = tuple(({
    "type": "function", "function": {
        "name": function.__name__, "description": description,
        "parameters": {"type": "object", "properties": properties,
                       "required": required, "additionalProperties": False},
    },
}, function) for function, description, properties, required in declarations)

(
    forget_node_memory_declaration,
    search_node_memory_declaration,
    memory_timeline_declaration,
    read_node_memory_declaration,
    add_node_memory_note_declaration,
) = (declaration for declaration, _ in TOOL_BINDINGS)


def install_tools(agent, reader: MemoryReader) -> None:
    """Explicit installation for callers that opt in; normal nodes use the memory Skill."""
    agent._agentpark_memory_reader = reader
    for declaration, function in TOOL_BINDINGS:
        agent.tools.register_external_tool(declaration, function)
