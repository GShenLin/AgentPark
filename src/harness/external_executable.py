"""Strict PATH-only resolution for externally installed standalone CLI binaries."""
from __future__ import annotations

import os
from pathlib import Path, PurePosixPath, PureWindowsPath


def _validate_command_name(executable: str, *, is_windows: bool) -> str:
    if not isinstance(executable, str) or not executable or executable != executable.strip():
        raise ValueError(f"External executable name must be a non-empty command name: {executable!r}")
    if any(sep in executable for sep in ("/", "\\")) or executable in {".", ".."} or (is_windows and ":" in executable):
        raise ValueError(f"External executable must be a bare command name, not a path: {executable!r}")
    return executable


def find_external_executable(
    executable: str,
    *,
    path_env: str | None = None,
    windows: bool | None = None,
) -> str | None:
    """Resolve an external binary strictly from explicit absolute directories in PATH.

    Never searches the current working directory, ignores empty or relative PATH
    entries, and on Windows only accepts standalone ``.exe`` binaries so shell
    wrappers (``.cmd``/``.bat``/``.ps1``) cannot be implicitly executed.
    """
    is_windows = (os.name == "nt") if windows is None else windows
    command = _validate_command_name(executable, is_windows=is_windows)
    raw_path = os.environ.get("PATH", "") if path_env is None else path_env
    if not raw_path:
        return None

    sep = ";" if is_windows else ":"
    abs_path_cls = PureWindowsPath if is_windows else PurePosixPath
    if is_windows:
        filename = command if command.lower().endswith(".exe") else f"{command}.exe"
    else:
        filename = command

    for raw_entry in raw_path.split(sep):
        entry = raw_entry.strip().strip('"') if is_windows else raw_entry.strip()
        if not entry or not abs_path_cls(entry).is_absolute():
            continue
        directory = Path(entry)
        try:
            if not directory.is_dir():
                continue
            candidate = directory / filename
            if not candidate.is_file():
                continue
            if not is_windows and not os.access(candidate, os.X_OK):
                continue
        except OSError:
            continue
        return os.path.abspath(candidate)
    return None
