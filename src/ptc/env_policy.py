"""Strict child environment scrubbing so PTC Python kernels never hold host secrets."""
from __future__ import annotations

import os
from typing import Mapping

_SAFE_EXACT_VARS = frozenset({
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TERM",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TEMP",
    "TMP",
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "PYTHONPATH",
    # Essential Windows variables (omitting SYSTEMROOT breaks Winsock / WinError 10106).
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "SYSTEMDRIVE",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "COMMONPROGRAMFILES",
    "NUMBER_OF_PROCESSORS",
    "OS",
    "PROCESSOR_ARCHITECTURE",
})

_SECRET_SUBSTRINGS = (
    "KEY",
    "TOKEN",
    "SECRET",
    "PASS",
    "PWD",
    "AUTH",
    "CREDENTIAL",
    "COOKIE",
    "SESSION",
    "PRIVATE",
    "CERT",
    "BEARER",
    "DSN",
    "DATABASE_URL",
    "REDIS_URL",
    "OPENAI_",
    "ANTHROPIC_",
    "GEMINI_",
    "GOOGLE_",
    "AZURE_",
    "AWS_",
    "GITHUB_",
    "GITLAB_",
    "SLACK_",
    "STRIPE_",
    "ARK_",
    "VOLC_",
    "DEEPSEEK_",
    "KIMI_",
    "MINIMAX_",
    "HF_",
    "HUGGINGFACE",
)


def is_secret_env_name(name: str) -> bool:
    upper = str(name or "").strip().upper()
    if not upper:
        return True
    if upper in _SAFE_EXACT_VARS:
        return False
    return any(marker in upper for marker in _SECRET_SUBSTRINGS)


def build_scrubbed_kernel_env(
    source_env: Mapping[str, str] | None = None,
    *,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return a minimal allowlisted env stripped of all host credentials."""
    raw = os.environ if source_env is None else source_env
    clean: dict[str, str] = {}
    for key, value in raw.items():
        upper = key.upper()
        if upper in _SAFE_EXACT_VARS and not is_secret_env_name(key):
            clean[key] = str(value)
    clean["PYTHONUTF8"] = "1"
    clean["PYTHONIOENCODING"] = "utf-8"
    clean["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        for key, value in extra.items():
            clean[str(key)] = str(value)
    return clean


__all__ = ["build_scrubbed_kernel_env", "is_secret_env_name"]
