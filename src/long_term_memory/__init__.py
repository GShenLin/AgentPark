"""Node-scoped extraction, consolidation and retrieval of durable memories."""
from __future__ import annotations

from src.node_storage.memory_hooks import register_memory_invalidate_hook


def _on_node_memory_invalidated(node_dir: str, reset: bool = False) -> None:
    from .store import invalidate_node_memory

    invalidate_node_memory(node_dir, reset=reset)


register_memory_invalidate_hook(_on_node_memory_invalidated)
