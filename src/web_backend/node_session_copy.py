"""Fork durable conversation state without copying the node or its live work."""
from pathlib import Path
from shutil import rmtree
from uuid import uuid4

from src.harness.branch_context import has_branch_context_seed, read_branch_context_seed, write_branch_context_seed
from src.node_storage.node_execution_context import resolve_node_storage_paths
from src.node_storage.session_snapshot import copy_history, copy_history_up_to
from src.node_storage.node_memory_transaction import run_memory_transaction
from src.node_storage.node_session_store import create_session, session_directory, title_session_from_history


COPY_TITLE_SUFFIX = "（副本）"
BRANCH_TITLE_SUFFIX = "（分支）"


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
            inherited_seed = read_branch_context_seed(source_dir) if has_branch_context_seed(source_dir) else None
            seed_endpoint = up_to_message_id or (
                str(inherited_seed.get("up_to_message_id") or "") if inherited_seed else ""
            )
            # An unused Codex session can have a selected thread ID but no persisted rollout.
            if config["type_id"] == "codex_node" and message_bytes:
                if truncated or inherited_seed is not None:
                    write_branch_context_seed(
                        destination,
                        source_session_id=source["id"],
                        up_to_message_id=seed_endpoint,
                    )
                else:
                    _fork_codex_history(config, source_dir, destination)
            elif config["type_id"] == "acp_agent_node":
                from src.harness.acp_sessions import fork_acp_session, prepare_acp_branched_session
                if (truncated or inherited_seed is not None) and message_bytes:
                    prepare_acp_branched_session(config_path, config, source_dir, destination)
                    write_branch_context_seed(
                        destination,
                        source_session_id=source["id"],
                        up_to_message_id=seed_endpoint,
                    )
                else:
                    fork_acp_session(config_path, config, source_dir, destination)
            # The directory becomes a discoverable session only after all history is ready.
            return create_session(config_path, title[:120 - len(suffix)] + suffix,
                                  session_id=new_id, category="default")
        except BaseException:
            rmtree(destination)
            raise

    return run_memory_transaction(**paths, operation=snapshot)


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
            # History copy stays strictly read-only/never; target permissions are re-verified on resume.
            fork = client.fork_thread(thread, sandbox="read-only", approval_policy="never")
        finally:
            client.close()
    write_selected_thread_id(str(destination / THREAD_STATE_FILENAME), fork)
