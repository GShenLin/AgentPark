"""Reset node-owned runtime memory after the caller has stopped node work.

CLI harness state lives in session directories; workspace files are user work.
Codex/Claude keep native archives outside the node, so only their live session
and node-owned resume selection are reset here.
"""
from __future__ import annotations

from pathlib import Path
import re
import shutil

from .branch_context import clear_branch_context_seed
from .file_lock import file_lease


CLI_HARNESSES = ("hermes_agent", "openclaw", "deepseek_harness", "pi", "minimax_code", "opencode", "antigravity", "gemini_cli")


def _clear_session_root(root: Path, owner: Path) -> list[str]:
    _require_owned_path(root, owner)
    cleared: list[str] = []
    with file_lease(root / ".session-state.lock", exclusive=True, timeout=2.0):
        # Clear all managed sessions, including those created before the
        # stable session pointer was introduced, not just the selected one.
        targets = [path for path in root.iterdir()
                   if re.fullmatch(r"[0-9a-f]{24}|[0-9a-f]{32}", path.name)]
        pointer = root / "current-session.json"
        if pointer.exists():
            targets.append(pointer)
        for path in targets:
            _require_owned_path(path, root)
        for path in targets:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
            cleared.append(str(path))
    return cleared


def _clear_acp_agent_memory(node: Path) -> list[str]:
    acp_root = node / ".harness" / "acp_agent"
    if not acp_root.is_dir():
        return []
    _require_owned_path(acp_root, node)
    cleared: list[str] = []
    for target_dir in acp_root.iterdir():
        if not target_dir.is_dir():
            continue
        _require_owned_path(target_dir, acp_root)
        cleared.extend(_clear_session_root(target_dir, acp_root))
    return cleared


def clear_harness_memory(
    node_directory: str,
    config: dict,
    *,
    include_subsessions: bool = True,
) -> tuple[str, ...]:
    node = Path(node_directory).resolve()
    from .process_manager import HarnessProcesses
    if HarnessProcesses._instance is not None:
        if include_subsessions:
            HarnessProcesses._instance.forget_under(node)
        else:
            HarnessProcesses._instance.forget(node)
    cleared: list[str] = []
    for harness_id in CLI_HARNESSES:
        root = node / ".harness" / harness_id
        if not root.exists():
            continue
        if harness_id == "openclaw":
            from .openclaw_session import OpenClawSessions
            if OpenClawSessions._instance is not None:
                OpenClawSessions._instance.close_under(root)
        cleared.extend(_clear_session_root(root, node))
    cleared.extend(_clear_acp_agent_memory(node))
    cleared.extend(_clear_managed_session(node, config))
    removed_seed = clear_branch_context_seed(node)
    if removed_seed:
        cleared.append(removed_seed)
    return tuple(cleared)


def _require_owned_path(path: Path, parent: Path) -> None:
    # Do not follow a junction/symlink into another node or a shared directory.
    if path.resolve() != path.absolute() or not path.resolve().is_relative_to(parent.resolve()):
        raise ValueError(f"Harness memory path is not owned by this node: {path}")


def _clear_managed_session(node: Path, config: dict) -> list[str]:
    node_type = config.get("type_id")
    if node_type == "codex_node":
        from nodes.codex_node.runtime.session_manager import CodexSessionManager
        from nodes.codex_node.runtime.thread_state import THREAD_STATE_FILENAME, session_runtime_key
        manager = CodexSessionManager.instance()
        filename = THREAD_STATE_FILENAME
    elif node_type == "claude_node":
        from src.harness.claude_sdk import ensure_sdk_on_path
        from nodes.claude_node.runtime.session_state import SESSION_STATE_FILENAME, session_runtime_key
        if ensure_sdk_on_path():
            from nodes.claude_node.runtime.session_manager import ClaudeSessionManager
            manager = ClaudeSessionManager.instance()
        else:
            manager = None
        filename = SESSION_STATE_FILENAME
    else:
        return []
    state = node / filename
    _require_owned_path(state, node)
    if manager is not None:
        manager.close_session(session_runtime_key(config.get("graph_id", "default"),
                                                  config.get("node_id", node.name), str(state)))
    if state.exists():
        state.unlink()
        return [str(state)]
    return []
