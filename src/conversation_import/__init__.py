"""Lossless external conversation snapshots, separate from node execution history."""
from __future__ import annotations

from src.node_storage.memory_hooks import register_memory_clear_hook


def _on_node_memory_cleared(node_dir: str) -> None:
    from .runtime import clear_imported_memories

    clear_imported_memories(node_dir)


register_memory_clear_hook(_on_node_memory_cleared)
