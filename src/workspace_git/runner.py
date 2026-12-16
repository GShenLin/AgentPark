from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Iterator

from .contracts import GitCommandError, GitWorkspaceError


MAX_GIT_OUTPUT_BYTES = 512 * 1024

_LOCKS_GUARD = threading.Lock()
_REPO_LOCKS: dict[str, threading.Lock] = {}


@dataclass(frozen=True)
class GitRunOutput:
    returncode: int
    stdout: str
    stderr: str
    truncated: bool = False


@contextmanager
def repo_operation_lock(repo_root: Path) -> Iterator[None]:
    key = os.path.normcase(str(repo_root.resolve()))
    with _LOCKS_GUARD:
        lock = _REPO_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _REPO_LOCKS[key] = lock
    with lock:
        yield


def _git_executable() -> str:
    git = shutil.which("git")
    if not git:
        raise GitWorkspaceError("Git executable was not found in PATH.")
    return git


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    env["GIT_PAGER"] = "cat"
    return env


def _decode_bounded(raw: bytes, max_bytes: int) -> tuple[str, bool]:
    if len(raw) <= max_bytes:
        return raw.decode("utf-8", errors="replace"), False
    return raw[:max_bytes].decode("utf-8", errors="replace"), True


def run_git(
    cwd: Path,
    args: list[str],
    *,
    timeout: float = 20.0,
    check: bool = True,
    input_bytes: bytes | None = None,
    max_output_bytes: int = MAX_GIT_OUTPUT_BYTES,
    stable_diagnostics: bool = False,
) -> GitRunOutput:
    git = _git_executable()
    cmd = [git, "--no-pager", "-c", "core.quotepath=false", *args]
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    env = _git_env()
    if stable_diagnostics:
        env.update(LC_ALL="C", LANGUAGE="C")
    try:
        completed = subprocess.run(
            cmd,
            cwd=str(cwd),
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            env=env,
            creationflags=creationflags,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitCommandError(
            f"Git command timed out after {int(timeout)}s: git {' '.join(args[:2])}",
            stderr="Command timed out. Check network connectivity or credential configuration.",
            returncode=124,
        ) from exc
    except OSError as exc:
        raise GitWorkspaceError(f"Failed to launch git: {exc}") from exc

    stdout, stdout_truncated = _decode_bounded(completed.stdout or b"", max_output_bytes)
    stderr, stderr_truncated = _decode_bounded(completed.stderr or b"", max_output_bytes)
    output = GitRunOutput(
        returncode=completed.returncode,
        stdout=stdout,
        stderr=stderr,
        truncated=stdout_truncated or stderr_truncated,
    )
    if check and output.returncode != 0:
        detail = (output.stderr or output.stdout).strip() or f"git exited with code {output.returncode}"
        raise GitCommandError(
            detail,
            stdout=output.stdout,
            stderr=output.stderr,
            returncode=output.returncode,
        )
    return output


def run_git_network(cwd: Path, args: list[str], *, timeout: float) -> GitRunOutput:
    deadline = time.monotonic() + timeout
    try:
        return run_git(cwd, args, timeout=timeout, stable_diagnostics=True)
    except GitCommandError as exc:
        remaining = deadline - time.monotonic()
        lines = exc.stderr.splitlines()
        if (
            remaining <= 0
            or exc.returncode != 128
            or "remote: Failed to authenticate user" not in lines
            or not any(
                line.startswith(("fatal: Authentication failed for 'http://", "fatal: Authentication failed for 'https://"))
                and line.endswith("'")
                for line in lines
            )
        ):
            raise

    # Git rejects the failed HTTP credential before exiting. The next command
    # asks the helper again, allowing GCM to refresh a stale access token.
    return run_git(cwd, args, timeout=remaining, stable_diagnostics=True)


def run_git_raw(
    cwd: Path,
    args: list[str],
    *,
    timeout: float = 20.0,
) -> tuple[int, bytes, bytes]:
    git = _git_executable()
    cmd = [git, "--no-pager", "-c", "core.quotepath=false", *args]
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        completed = subprocess.run(
            cmd,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            env=_git_env(),
            creationflags=creationflags,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitCommandError(
            f"Git command timed out after {int(timeout)}s: git {' '.join(args[:2])}",
            stderr="Command timed out.",
            returncode=124,
        ) from exc
    except OSError as exc:
        raise GitWorkspaceError(f"Failed to launch git: {exc}") from exc
    return completed.returncode, completed.stdout or b"", completed.stderr or b""
