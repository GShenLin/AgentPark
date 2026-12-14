"""Lifecycle hooks registered by higher subsystems for memory clear/invalidation."""
from __future__ import annotations

import importlib
import threading
from pathlib import Path
from typing import Callable

_LOCK = threading.Lock()
_MEMORY_CLEAR_HOOKS: list[Callable[[str], None]] = []
_CONVERSATION_CLEAR_HOOKS: list[Callable[[str], None]] = []
_INVALIDATE_HOOKS: list[Callable[[str, bool], None]] = []


def register_memory_clear_hook(fn: Callable[[str], None]) -> None:
    with _LOCK:
        if fn not in _MEMORY_CLEAR_HOOKS:
            _MEMORY_CLEAR_HOOKS.append(fn)


def register_conversation_clear_hook(fn: Callable[[str], None]) -> None:
    with _LOCK:
        if fn not in _CONVERSATION_CLEAR_HOOKS:
            _CONVERSATION_CLEAR_HOOKS.append(fn)


def register_memory_invalidate_hook(fn: Callable[[str, bool], None]) -> None:
    with _LOCK:
        if fn not in _INVALIDATE_HOOKS:
            _INVALIDATE_HOOKS.append(fn)


def notify_memory_cleared(node_dir: str) -> None:
    with _LOCK:
        hooks = tuple(_MEMORY_CLEAR_HOOKS)
    if not hooks and node_dir and Path(node_dir).exists():
        importlib.import_module("src.conversation_import")
        with _LOCK:
            hooks = tuple(_MEMORY_CLEAR_HOOKS)
    for hook in hooks:
        hook(node_dir)


def notify_conversation_cleared(node_dir: str) -> None:
    if node_dir:
        for filename in ("agent_skill_state.json", "knowledge_deposits.json"):
            (Path(node_dir) / filename).unlink(missing_ok=True)
    with _LOCK:
        hooks = tuple(_CONVERSATION_CLEAR_HOOKS)
    for hook in hooks:
        hook(node_dir)


def notify_memory_invalidated(node_dir: str, *, reset: bool = False) -> None:
    with _LOCK:
        hooks = tuple(_INVALIDATE_HOOKS)
    if not hooks and node_dir and (Path(node_dir) / "long_term_memory").exists():
        importlib.import_module("src.long_term_memory")
        with _LOCK:
            hooks = tuple(_INVALIDATE_HOOKS)
    for hook in hooks:
        hook(node_dir, reset)


__all__ = [
    "notify_conversation_cleared",
    "notify_memory_cleared",
    "notify_memory_invalidated",
    "register_conversation_clear_hook",
    "register_memory_invalidate_hook",
    "register_memory_clear_hook",
]
