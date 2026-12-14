"""Native Android Python installation, without downloading a desktop interpreter."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import sys
import tomllib

from .process import run_process

_SPECIFIER_RE = re.compile(r"^\s*(===|==|!=|<=|>=|~=|<|>)\s*([0-9]+(?:\.[0-9]+)*(?:\.\*)?)\s*$")
_VERSION_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)*)(?:(?:a|b|rc|dev|post|\.dev|\.post)[0-9]*|\+.*)?\s*$")


def _parse_release(raw: str) -> tuple[int, ...]:
    match = _VERSION_RE.match(raw)
    if not match:
        raise ValueError(f"Unsupported Python version string: {raw!r}")
    return tuple(int(part) for part in match.group(1).split("."))


def _pad(left: tuple[int, ...], right: tuple[int, ...]) -> tuple[tuple[int, ...], tuple[int, ...]]:
    size = max(len(left), len(right))
    return left + (0,) * (size - len(left)), right + (0,) * (size - len(right))


def _version_matches(version_str: str, requirement: str) -> bool:
    actual = _parse_release(version_str)
    clauses = [clause.strip() for clause in requirement.split(",") if clause.strip()]
    if not clauses:
        raise ValueError(f"Empty Python version specifier: {requirement!r}")
    for clause in clauses:
        match = _SPECIFIER_RE.match(clause)
        if not match:
            raise ValueError(f"Unsupported requires-python clause: {clause!r}")
        op, raw_target = match.groups()
        if raw_target.endswith(".*"):
            prefix = tuple(int(part) for part in raw_target[:-2].split("."))
            same_prefix = _pad(actual[: len(prefix)], prefix)[0] == prefix
            if op == "==":
                ok = same_prefix
            elif op == "!=":
                ok = not same_prefix
            else:
                raise ValueError(f"Wildcard is only valid with == or !=: {clause!r}")
        else:
            target = tuple(int(part) for part in raw_target.split("."))
            lhs, rhs = _pad(actual, target)
            if op == ">=":
                ok = lhs >= rhs
            elif op == "<=":
                ok = lhs <= rhs
            elif op == ">":
                ok = lhs > rhs
            elif op == "<":
                ok = lhs < rhs
            elif op in ("==", "==="):
                ok = lhs == rhs
            elif op == "!=":
                ok = lhs != rhs
            elif op == "~=":
                if len(target) < 2:
                    raise ValueError(f"Compatible release (~=) requires major.minor: {clause!r}")
                upper = target[:-2] + (target[-2] + 1,)
                ok = lhs >= rhs and _pad(actual, upper)[0] < _pad(actual, upper)[1]
            else:
                raise ValueError(f"Unsupported operator in requires-python: {clause!r}")
        if not ok:
            return False
    return True


def is_android() -> bool:
    return sys.platform == "android" or hasattr(sys, "getandroidapilevel") or "TERMUX_VERSION" in os.environ


def compatible_python(python: Path, source: Path, requirement: str) -> str:
    candidates = [str(python)] if python.is_file() else [sys.executable]
    if not python.is_file():
        for name in ("python3.13", "python3.12", "python3.11"):
            candidate = shutil.which(name)
            if candidate and candidate not in candidates:
                candidates.append(candidate)
    versions = []
    for interpreter in candidates:
        version = run_process([interpreter, "-c", "import platform; print(platform.python_version())"],
                              cwd=str(source), timeout=20).strip()
        if _version_matches(version, requirement):
            return interpreter
        versions.append(version)
    raise ValueError(f"Hermes requires Python {requirement}, but Android/Termux Python is {', '.join(versions)}. "
                     "Install a compatible native interpreter (TUR provides python3.13), or use a supported Linux environment. "
                     "An existing incompatible virtual environment must be recreated.")


def install_android(python: Path, source: Path, output: list[str]) -> None:
    project = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    requirement = project.get("requires-python")
    if not isinstance(requirement, str) or not requirement:
        raise ValueError("Hermes package does not declare requires-python.")
    interpreter = compatible_python(python, source, requirement)
    constraints = source / "constraints-termux.txt"
    if not constraints.is_file():
        raise ValueError("This Hermes release does not provide constraints-termux.txt for Android installation.")
    if not python.is_file():
        output.append(run_process([interpreter, "-m", "venv", str(python.parent.parent)],
                                  cwd=str(source), timeout=180))
    env = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME"}}
    env["VIRTUAL_ENV"] = str(python.parent.parent)
    if hasattr(sys, "getandroidapilevel"):
        env["ANDROID_API_LEVEL"] = str(sys.getandroidapilevel())
    output.append(run_process([str(python), "-m", "pip", "install", "setuptools", "wheel"],
                              cwd=str(source), env=env, timeout=300))
    # Use the release's own native dependency preparation, retaining its pinned versions.
    prepare = source / "scripts" / "install_psutil_android.py"
    if sys.platform == "android" and prepare.is_file():
        import shlex
        output.append(run_process([str(python), str(prepare), "--pip", shlex.join([str(python), "-m", "pip"])],
                                  cwd=str(source), env=env, timeout=900))
    output.append(run_process([str(python), "-m", "pip", "install", "-e", str(source), "-c", str(constraints)],
                              cwd=str(source), env=env, timeout=3600))
