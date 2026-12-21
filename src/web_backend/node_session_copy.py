"""Fork durable conversation state without copying the node or its live work."""
from pathlib import Path
from shutil import rmtree
from uuid import uuid4

from src.node_storage.node_execution_context import resolve_node_storage_paths
from src.node_storage.session_snapshot import copy_history, copy_history_up_to
from src.node_storage.node_memory_transaction import run_memory_transaction
from src.node_storage.node_session_store import create_session, session_directory, title_session_from_history


COPY_TITLE_SUFFIX = "（副本）"
BRANCH_TITLE_SUFFIX = "（分支）"


class SessionBranchUnsupportedError(ValueError):
    """Raised when a native session backend cannot fork from an earlier message."""


def copy_session(
    config_path: str,
    source: dict,
    config: dict,
    *,
    up_to_message_id: str | None = None,
) -> dict:
    """Called under the node runtime lock, with the source session quiescent."""
    source_dir = session_directory(config_path, source["id"])
    new_id = uuid4().hex
    destination = session_directory(config_path, new_id)
    paths = resolve_node_storage_paths(config_path, source["id"])

    def snapshot():
        title = title_session_from_history(config_path, source)["title"]
        destination.mkdir(parents=True)
        try:
            if up_to_message_id is None:
                message_bytes = copy_history(source_dir, destination)
                truncated = False
                suffix = COPY_TITLE_SUFFIX
            else:
                copied = copy_history_up_to(source_dir, destination, up_to_message_id)
                message_bytes = copied.message_bytes
                truncated = copied.truncated
                suffix = BRANCH_TITLE_SUFFIX
            # An unused Codex session can have a selected thread ID but no persisted rollout.
            if config["type_id"] == "codex_node" and message_bytes:
                _fork_codex_history(config, source_dir, destination, truncated=truncated)
            elif config["type_id"] == "acp_agent_node":
                from src.harness.acp_sessions import fork_acp_session
                fork_acp_session(config_path, config, source_dir, destination, truncated=truncated)
            # The directory becomes a discoverable session only after all history is ready.
            return create_session(config_path, title[:120 - len(suffix)] + suffix,
                                  session_id=new_id)
        except BaseException:
            rmtree(destination)
            raise

    return run_memory_transaction(**paths, operation=snapshot)


def _fork_codex_history(config: dict, source: Path, destination: Path, *, truncated: bool = False) -> None:
    from nodes.codex_node.runtime.app_server_client import CodexAppServerClient
    from nodes.codex_node.runtime.thread_state import (
        THREAD_STATE_FILENAME, read_selected_thread_id, write_selected_thread_id,
    )
    from src.harness.install_manager import resolve_command, runtime_lease

    thread = read_selected_thread_id(str(source / THREAD_STATE_FILENAME))
    if not thread:
        return  # A session can have been created without ever launching Codex.
    if truncated:
        raise SessionBranchUnsupportedError(
            "当前 Codex 会话使用原生线程上下文，暂不支持从历史中间消息分支；请从末尾消息分支或复制完整会话"
        )
    with runtime_lease("codex"):
        client = CodexAppServerClient(resolve_command("codex", config.get("codex_command", "codex")))
        try:
            fork = client.fork_thread(thread)
        finally:
            client.close()
    write_selected_thread_id(str(destination / THREAD_STATE_FILENAME), fork)
