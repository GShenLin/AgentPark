"""Workspace-scoped Process Broker client registry and shutdown helpers."""
from __future__ import annotations

import os
import threading

from src.workspace_settings import get_workspace_root
from .client import ProcessBrokerClient

_CLIENT_LOCK = threading.Lock()
_WORKSPACE_CLIENTS: dict[str, ProcessBrokerClient] = {}


def is_process_broker_enabled() -> bool:
    disabled = str(os.environ.get("AGENTPARK_DISABLE_PROCESS_BROKER") or "").strip().lower()
    if disabled in {"1", "true", "yes"}:
        return False
    explicit_root = str(os.environ.get("AGENTPARK_PROCESS_BROKER_ROOT") or "").strip()
    if explicit_root:
        return True
    # Avoid touching the live workspace broker during pytest unless explicitly configured.
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return True


def resolve_broker_workspace_root(workspace_root: str | None = None) -> str:
    if workspace_root:
        return os.path.abspath(workspace_root)
    explicit = str(os.environ.get("AGENTPARK_PROCESS_BROKER_ROOT") or "").strip()
    if explicit:
        return os.path.abspath(explicit)
    return os.path.abspath(get_workspace_root())


def get_workspace_process_broker(workspace_root: str | None = None) -> ProcessBrokerClient | None:
    if workspace_root is None and not is_process_broker_enabled():
        return None
    root = resolve_broker_workspace_root(workspace_root)
    key = os.path.normcase(root)
    with _CLIENT_LOCK:
        client = _WORKSPACE_CLIENTS.get(key)
        if client is None:
            client = ProcessBrokerClient(root)
            _WORKSPACE_CLIENTS[key] = client
        return client


def shutdown_workspace_process_broker(workspace_root: str | None = None) -> bool:
    root = resolve_broker_workspace_root(workspace_root)
    key = os.path.normcase(root)
    client = ProcessBrokerClient(root, auto_launch=False)
    stopped = client.shutdown_broker()
    with _CLIENT_LOCK:
        _WORKSPACE_CLIENTS.pop(key, None)
    return stopped


def peek_cached_process_broker_endpoint(workspace_root: str | None = None):
    root = resolve_broker_workspace_root(workspace_root)
    key = os.path.normcase(root)
    with _CLIENT_LOCK:
        client = _WORKSPACE_CLIENTS.get(key)
    if client is None:
        return None
    with client._lock:
        return client._endpoint


def peek_running_process_broker(
    workspace_root: str | None = None,
    *,
    allow_draining: bool = False,
) -> ProcessBrokerClient | None:
    if workspace_root is None and not is_process_broker_enabled():
        return None
    root = resolve_broker_workspace_root(workspace_root)
    cached_ep = peek_cached_process_broker_endpoint(root)
    client = ProcessBrokerClient(root, endpoint=cached_ep, auto_launch=False)
    if client.peek_endpoint(allow_draining=allow_draining) is None:
        return None
    return client
