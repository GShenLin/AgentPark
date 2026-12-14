"""Fork durable conversation state without copying the node or its live work."""
from pathlib import Path
from shutil import copyfile, rmtree
from stat import S_ISREG
from uuid import uuid4

from src.conversation_context.checkpoint import FILENAME as CHECKPOINT_FILENAME

from src.node_storage.node_execution_context import resolve_node_storage_paths
from src.node_storage.node_memory_paths import MEMORY_FILENAME, MESSAGES_FILENAME, iter_archive_date_dirs
from src.node_storage.node_memory_transaction import run_memory_transaction
from src.node_storage.node_session_store import create_session, session_directory, title_session_from_history


COPY_TITLE_SUFFIX = "（副本）"


def copy_session(config_path: str, source: dict, config: dict) -> dict:
    """Called under the node runtime lock, with the source session quiescent."""
    source_dir = session_directory(config_path, source["id"])
    new_id = uuid4().hex
    destination = session_directory(config_path, new_id)
    paths = resolve_node_storage_paths(config_path, source["id"])

    def snapshot():
        title = title_session_from_history(config_path, source)["title"]
        destination.mkdir(parents=True)
        try:
            directories = [source_dir, *map(Path, iter_archive_date_dirs(str(source_dir), reverse=False))]
            message_bytes = 0
            for directory in directories:
                relative = directory.relative_to(source_dir)
                message_bytes += _copy_history_file(source_dir, destination, relative / MESSAGES_FILENAME)
                _copy_history_file(source_dir, destination, relative / MEMORY_FILENAME)
            _copy_history_file(source_dir, destination, Path(CHECKPOINT_FILENAME))
            # An unused Codex session can have a selected thread ID but no persisted rollout.
            if config["type_id"] == "codex_node" and message_bytes:
                _fork_codex_history(config, source_dir, destination)
            elif config["type_id"] == "acp_agent_node":
                from src.harness.acp_sessions import fork_acp_session
                fork_acp_session(config_path, config, source_dir, destination)
            # The directory becomes a discoverable session only after all history is ready.
            return create_session(config_path, title[:120 - len(COPY_TITLE_SUFFIX)] + COPY_TITLE_SUFFIX,
                                  session_id=new_id)
        except BaseException:
            rmtree(destination)
            raise

    return run_memory_transaction(**paths, operation=snapshot)


def _copy_history_file(source: Path, destination: Path, relative: Path) -> int:
    path = source / relative
    try:
        info = path.stat()
    except FileNotFoundError:
        return 0
    if not S_ISREG(info.st_mode) or path.resolve() != path:
        raise ValueError(f"Invalid session history file: {path}")
    target = destination / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    copyfile(path, target)
    return info.st_size


def _fork_codex_history(config: dict, source: Path, destination: Path) -> None:
    from nodes.codex_node.runtime.app_server_client import CodexAppServerClient
    from nodes.codex_node.runtime.thread_state import (
        THREAD_STATE_FILENAME, read_selected_thread_id, write_selected_thread_id,
    )
    from src.harness.install_manager import resolve_command, runtime_lease

    thread = read_selected_thread_id(str(source / THREAD_STATE_FILENAME))
    if not thread:
        return  # A session can have been created without ever launching Codex.
    with runtime_lease("codex"):
        client = CodexAppServerClient(resolve_command("codex", config.get("codex_command", "codex")))
        try:
            fork = client.fork_thread(thread)
        finally:
            client.close()
    write_selected_thread_id(str(destination / THREAD_STATE_FILENAME), fork)
