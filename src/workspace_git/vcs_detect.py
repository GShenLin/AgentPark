from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess

from .contracts import (
    GitCommandError,
    PerforceConnectionConfig,
    ResolvedVcsProvider,
    VcsProvider,
)
from .runner import MAX_GIT_OUTPUT_BYTES


@dataclass(frozen=True)
class VcsCommandOutput:
    returncode: int
    stdout: str
    stderr: str
    truncated: bool = False


def _find_upward(workspace_path: Path, names: tuple[str, ...]) -> Path | None:
    current = workspace_path.resolve()
    for directory in (current, *current.parents):
        for name in names:
            if (directory / name).exists():
                return directory
    return None


def _has_perforce_hint(workspace_path: Path, p4_config: PerforceConnectionConfig | None = None) -> bool:
    if p4_config and (p4_config.p4port.strip() or p4_config.p4client.strip()):
        return True
    p4config_name = os.environ.get("P4CONFIG", "").strip()
    candidates = tuple(
        name
        for name in (p4config_name, ".p4config", "p4config", "p4config.txt")
        if name
    )
    if _find_upward(workspace_path, candidates) is not None:
        return True
    if os.environ.get("P4CLIENT", "").strip() or os.environ.get("P4PORT", "").strip():
        return shutil.which("p4") is not None
    return False


def detect_available_vcs(
    workspace_path: Path,
    p4_config: PerforceConnectionConfig | None = None,
) -> list[ResolvedVcsProvider]:
    available: list[ResolvedVcsProvider] = []
    if _find_upward(workspace_path, (".git",)) is not None:
        available.append("git")
    if _find_upward(workspace_path, (".svn",)) is not None:
        available.append("svn")
    if _has_perforce_hint(workspace_path, p4_config):
        available.append("perforce")
    return available


def resolve_vcs_provider(
    workspace_path: Path,
    requested: VcsProvider,
    p4_config: PerforceConnectionConfig | None = None,
) -> tuple[ResolvedVcsProvider, list[ResolvedVcsProvider]]:
    available = detect_available_vcs(workspace_path, p4_config)
    if requested != "auto":
        return requested, available
    if available:
        return available[0], available
    return "git", available


def run_vcs_command(
    executable: str,
    cwd: Path,
    args: list[str],
    *,
    timeout: float = 30.0,
    input_bytes: bytes | None = None,
    env_overrides: dict[str, str] | None = None,
    check: bool = True,
    max_output_bytes: int = MAX_GIT_OUTPUT_BYTES,
) -> VcsCommandOutput:
    binary = shutil.which(executable)
    if not binary:
        raise GitCommandError(f"{executable} CLI is not installed or not in PATH.", returncode=127)

    env = dict(os.environ)
    env.setdefault("LANG", "C.UTF-8")
    env.setdefault("LC_ALL", "C.UTF-8")
    if env_overrides:
        env.update(env_overrides)

    kwargs: dict[str, object] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        completed = subprocess.run(
            [binary, *args],
            cwd=str(cwd),
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            env=env,
            **kwargs,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitCommandError(
            f"{executable} {' '.join(args[:2])} timed out after {int(timeout)}s.",
            stderr=f"Command timed out after {int(timeout)}s.",
            returncode=124,
        ) from exc

    raw_stdout = completed.stdout or b""
    truncated = len(raw_stdout) > max_output_bytes
    if truncated:
        raw_stdout = raw_stdout[:max_output_bytes]
    stdout = raw_stdout.decode("utf-8", errors="replace")
    stderr = (completed.stderr or b"").decode("utf-8", errors="replace")

    if check and completed.returncode != 0:
        detail = stderr.strip() or stdout.strip() or f"{executable} exited with code {completed.returncode}"
        raise GitCommandError(detail, stdout=stdout, stderr=stderr, returncode=completed.returncode)

    return VcsCommandOutput(
        returncode=completed.returncode,
        stdout=stdout,
        stderr=stderr,
        truncated=truncated,
    )
