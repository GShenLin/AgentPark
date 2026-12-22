"""WorkBuddy owns the sign-in flow and credentials; AgentPark only launches its CLI."""
from __future__ import annotations

import os
import subprocess
import time
from concurrent.futures import Future
from pathlib import Path
from threading import Lock, Thread
from typing import TYPE_CHECKING, Literal, TypedDict

from src.harness.acp_client import AcpClient, AcpRemoteError
from src.harness.acp_controls import initialize
from src.harness.acp_targets import TARGETS
from src.harness.install_manager import HarnessExecutableNotFound, command_argv, runtime_lease
from src.harness.node_runtime import NodeRuntime, find_node_runtime, format_posix_shell_command
from src.runtime_cancellation import CancellationRequested
from src.workspace_settings import get_workspace_root

if TYPE_CHECKING:
    from .native_local_accounts import LocalCliAccountStatus

TARGET_ID = "workbuddy_cli"
_LOGIN_LOCK = Lock()


class _TerminalLogin(TypedDict):
    kind: Literal["terminal"]


class _ManualLogin(TypedDict):
    kind: Literal["manual"]
    command: str


def _workspace() -> str:
    workspace = Path(get_workspace_root()) / ".runtime" / "workbuddy-account"
    workspace.mkdir(parents=True, exist_ok=True)
    return str(workspace.resolve())


def _can_open_session(argv: list[str], *, node_rt: NodeRuntime | None) -> bool:
    target = TARGETS[TARGET_ID]
    cwd = _workspace()
    env = os.environ.copy()
    if node_rt is not None:
        node_rt.configure_env(env)
    target.configure_env(env)
    deadline = time.monotonic() + 15
    client = AcpClient([*argv, *target.args], cwd=cwd, env=env, on_update=lambda _: None,
                       cancel_source=lambda: time.monotonic() >= deadline)
    try:
        initialize(client)
        try:
            response = client.request("session/new", {"cwd": cwd, "mcpServers": []})
        except AcpRemoteError as exc:
            if exc.code == -32000 and isinstance(exc.data, dict) and exc.data.get("category") == "auth":
                return False
            raise
        session_id = response.get("sessionId")
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("WorkBuddy ACP did not return a session ID.")
        return True
    finally:
        client.close()


def read_workbuddy_cli_local_account() -> LocalCliAccountStatus:
    installed = ready = error = None
    try:
        with runtime_lease(TARGET_ID):
            node_rt = find_node_runtime()
            argv = command_argv(TARGET_ID, runtime=node_rt)
            installed = True
            ready = _can_open_session(argv, node_rt=node_rt)
    except HarnessExecutableNotFound:
        installed = False
    except CancellationRequested:
        error = "WorkBuddy ACP status check timed out."
    except (OSError, RuntimeError, ValueError) as exc:
        # Diagnostic type is useful, but remote errors and stderr can contain sensitive data.
        error = f"WorkBuddy CLI status could not be verified ({type(exc).__name__})."
    return {
        "id": TARGET_ID, "label": TARGETS[TARGET_ID].label, "cliInstalled": installed, "loggedIn": ready,
        "account": None, "plan": None, "authMode": None, "expiresAt": None, "expired": False,
        "sourcePath": None, "details": [], "error": error, "supportsUsage": False,
        "supportsCodexSync": False, "checkedAt": int(time.time() * 1000),
    }


def _run_login_terminal(launched: Future[None]) -> None:
    try:
        with runtime_lease(TARGET_ID):
            node_rt = find_node_runtime()
            env = os.environ.copy()
            if node_rt is not None:
                node_rt.configure_env(env)
            process = subprocess.Popen(command_argv(TARGET_ID, runtime=node_rt), cwd=_workspace(),
                                       env=env, creationflags=subprocess.CREATE_NEW_CONSOLE)
            launched.set_result(None)
            process.wait()
    except (OSError, RuntimeError, ValueError) as exc:
        if launched.done():
            raise
        launched.set_exception(exc)
    finally:
        _LOGIN_LOCK.release()


def start_workbuddy_cli_login() -> _TerminalLogin | _ManualLogin:
    if os.name != "nt":
        with runtime_lease(TARGET_ID):
            node_rt = find_node_runtime()
            argv = command_argv(TARGET_ID, runtime=node_rt)
            return {"kind": "manual", "command": format_posix_shell_command(argv, cwd=_workspace(), runtime=node_rt)}
    if not _LOGIN_LOCK.acquire(blocking=False):
        raise RuntimeError("A WorkBuddy terminal is already open. Continue sign-in there.")
    launched: Future[None] = Future()
    try:
        Thread(target=_run_login_terminal, args=(launched,), name="workbuddy-login", daemon=True).start()
    except RuntimeError:
        _LOGIN_LOCK.release()
        raise
    launched.result()
    return {"kind": "terminal"}
