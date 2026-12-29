"""PreToolUse event/decision contracts and SHA-256 pinned external command hooks."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Literal

from src.permissions.policy import linear_wildcard_match

DecisionAction = Literal["continue", "deny", "rewrite"]
_VALID_DECISIONS = frozenset({"continue", "deny", "rewrite"})
_ALLOWED_HOOK_RESPONSE_KEYS = frozenset({"decision", "reason", "updated_input"})


class PreToolUseHookTrustError(PermissionError):
    """Raised when an external PreToolUse hook lacks a valid SHA-256 pin or its script drifted."""


@dataclass(frozen=True)
class PreToolUseEvent:
    tool_name: str
    tool_call_id: str
    arguments: dict[str, Any]
    cwd: str = ""
    agent_id: str = ""
    session_id: str = ""
    is_remote: bool = False

    def with_arguments(self, updated_arguments: dict[str, Any]) -> "PreToolUseEvent":
        return PreToolUseEvent(
            tool_name=self.tool_name,
            tool_call_id=self.tool_call_id,
            arguments=dict(updated_arguments),
            cwd=self.cwd,
            agent_id=self.agent_id,
            session_id=self.session_id,
            is_remote=self.is_remote,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_name": self.tool_name,
            "tool_call_id": self.tool_call_id,
            "arguments": dict(self.arguments),
            "cwd": self.cwd,
            "agent_id": self.agent_id,
            "session_id": self.session_id,
            "is_remote": bool(self.is_remote),
        }


@dataclass(frozen=True)
class PreToolUseDecision:
    decision: DecisionAction
    reason: str = ""
    updated_input: dict[str, Any] | None = None
    rewritten: bool = False
    source: str = ""

    def __post_init__(self) -> None:
        if self.decision not in _VALID_DECISIONS:
            raise ValueError(
                f"PreToolUseDecision.decision must be one of {sorted(_VALID_DECISIONS)}, got {self.decision!r}."
            )
        if self.decision == "rewrite" and not isinstance(self.updated_input, dict):
            raise ValueError("PreToolUseDecision with decision='rewrite' requires a dict updated_input.")


def _resolve_hook_script_paths(
    command: Sequence[str],
    script_path: str | Path | None,
    *,
    cwd: str | Path | None = None,
) -> tuple[Path, ...]:
    base_dir = Path(cwd) if cwd and os.path.isdir(str(cwd)) else None
    if script_path is not None:
        raw_script = Path(script_path)
        candidate = (base_dir / raw_script) if (base_dir is not None and not raw_script.is_absolute()) else raw_script
        if not candidate.is_file():
            raise PreToolUseHookTrustError(f"Pinned PreToolUse hook script not found: {candidate}")
        return (candidate.resolve(),)
    found: list[Path] = []
    seen: set[Path] = set()
    for index, token in enumerate(command):
        if not isinstance(token, str) or not token.strip():
            continue
        if index > 0 and token.startswith("-"):
            continue
        raw_token = Path(token)
        if index == 0 and os.sep not in token and (os.altsep is None or os.altsep not in token):
            which_hit = shutil.which(token)
            if which_hit:
                resolved = Path(which_hit).resolve()
                if resolved.is_file() and resolved not in seen:
                    seen.add(resolved)
                    found.append(resolved)
            continue
        candidate = (base_dir / raw_token) if (base_dir is not None and not raw_token.is_absolute()) else raw_token
        if candidate.is_file():
            resolved = candidate.resolve()
            if resolved not in seen:
                seen.add(resolved)
                found.append(resolved)
    return tuple(found)


def compute_hook_sha256(
    *,
    key: str,
    command: Sequence[str],
    script_path: str | Path | None = None,
    timeout_ms: int = 10_000,
    tool_matcher: str | None = None,
    on_failure: str = "block",
    cwd: str | Path | None = None,
) -> str:
    """Compute canonical SHA-256 pin over the hook declaration spec and executable script bytes."""
    normalized_cmd = [str(part) for part in command]
    if not normalized_cmd:
        raise PreToolUseHookTrustError("PreToolUse hook command must be non-empty.")
    script_digests: list[dict[str, str]] = []
    for path in _resolve_hook_script_paths(normalized_cmd, script_path, cwd=cwd):
        try:
            content = path.read_bytes()
        except OSError as exc:
            raise PreToolUseHookTrustError(f"Failed to read pinned hook script {path}: {exc}") from exc
        script_digests.append({
            "path": str(path).replace("\\", "/"),
            "sha256": hashlib.sha256(content).hexdigest(),
        })
    if not script_digests:
        raise PreToolUseHookTrustError("Pinned PreToolUse hook must resolve to at least one existing script or executable.")
    spec_payload = {
        "key": str(key or "").strip(),
        "command": normalized_cmd,
        "script_path": str(script_path).replace("\\", "/") if script_path is not None else None,
        "timeout_ms": int(timeout_ms),
        "tool_matcher": str(tool_matcher) if tool_matcher is not None else None,
        "on_failure": str(on_failure),
        "scripts": script_digests,
    }
    canonical = json.dumps(spec_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


@dataclass(frozen=True)
class PinnedCommandHook:
    """External subprocess PreToolUse hook guarded by declaration + script SHA-256 pinning."""

    key: str
    command: tuple[str, ...]
    sha256_hash: str
    script_path: str | None = None
    timeout_ms: int = 10_000
    tool_matcher: str | None = None
    on_failure: Literal["block"] = "block"

    def __post_init__(self) -> None:
        if isinstance(self.command, (list, tuple)):
            object.__setattr__(self, "command", tuple(str(x) for x in self.command))
        else:
            raise TypeError("PinnedCommandHook.command must be a sequence of strings.")
        if not self.command:
            raise ValueError("PinnedCommandHook.command must be non-empty.")
        if isinstance(self.timeout_ms, bool) or not isinstance(self.timeout_ms, int) or self.timeout_ms <= 0:
            raise ValueError("PinnedCommandHook.timeout_ms must be a positive integer.")
        if self.on_failure != "block":
            raise ValueError("PinnedCommandHook only supports fail-closed on_failure='block'.")

    def compute_sha256(self, *, cwd: str | Path | None = None) -> str:
        return compute_hook_sha256(
            key=self.key,
            command=self.command,
            script_path=self.script_path,
            timeout_ms=self.timeout_ms,
            tool_matcher=self.tool_matcher,
            on_failure=self.on_failure,
            cwd=cwd,
        )

    def verify_pin(self, *, cwd: str | Path | None = None) -> None:
        key = str(self.key or "").strip()
        expected = str(self.sha256_hash or "").strip().lower()
        if not key:
            raise PreToolUseHookTrustError("PreToolUse command hook requires a non-empty pin key.")
        if not expected:
            raise PreToolUseHookTrustError(f"PreToolUse command hook {key!r} is missing required sha256_hash pin.")
        actual = self.compute_sha256(cwd=cwd).lower()
        if not hmac.compare_digest(actual, expected):
            raise PreToolUseHookTrustError(
                f"PreToolUse command hook {key!r} SHA-256 pin mismatch "
                f"(expected {expected[:12]}..., got {actual[:12]}...)."
            )

    def evaluate(self, event: PreToolUseEvent) -> PreToolUseDecision:
        if self.tool_matcher and not linear_wildcard_match(self.tool_matcher, event.tool_name):
            return PreToolUseDecision(decision="continue")
        exec_cwd = event.cwd if event.cwd and os.path.isdir(event.cwd) else None
        self.verify_pin(cwd=exec_cwd)
        source = f"hook:{self.key}"
        try:
            proc = subprocess.run(
                list(self.command),
                input=json.dumps(event.to_dict(), ensure_ascii=False),
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=self.timeout_ms / 1000.0,
                cwd=exec_cwd,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return PreToolUseDecision(
                decision="deny",
                reason=f"PreToolUse hook {self.key!r} timed out after {self.timeout_ms}ms (fail-closed).",
                source=source,
            )
        except OSError as exc:
            return PreToolUseDecision(
                decision="deny",
                reason=f"PreToolUse hook {self.key!r} failed to execute: {exc}",
                source=source,
            )
        if proc.returncode != 0:
            stderr_preview = (proc.stderr or "").strip()[:200]
            detail = f": {stderr_preview}" if stderr_preview else ""
            return PreToolUseDecision(
                decision="deny",
                reason=f"PreToolUse hook {self.key!r} exited with code {proc.returncode}{detail}",
                source=source,
            )
        return parse_hook_stdout_decision(proc.stdout or "", hook_key=self.key, source=source)


def parse_hook_stdout_decision(raw_stdout: str, *, hook_key: str, source: str) -> PreToolUseDecision:
    text = raw_stdout.strip()
    if not text:
        return PreToolUseDecision(decision="deny", reason=f"PreToolUse hook {hook_key!r} returned empty stdout (fail-closed).", source=source)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        return PreToolUseDecision(decision="deny", reason=f"PreToolUse hook {hook_key!r} returned invalid JSON stdout: {exc}", source=source)
    if not isinstance(payload, dict):
        return PreToolUseDecision(decision="deny", reason=f"PreToolUse hook {hook_key!r} stdout must be a JSON object.", source=source)
    unknown_keys = set(payload.keys()) - _ALLOWED_HOOK_RESPONSE_KEYS
    if unknown_keys:
        return PreToolUseDecision(decision="deny", reason=f"PreToolUse hook {hook_key!r} returned unexpected fields: {sorted(unknown_keys)}", source=source)
    decision = payload.get("decision")
    if decision not in _VALID_DECISIONS:
        return PreToolUseDecision(decision="deny", reason=f"PreToolUse hook {hook_key!r} returned invalid decision {decision!r}.", source=source)
    reason = str(payload.get("reason") or "").strip()
    updated_input = payload.get("updated_input")
    if decision == "rewrite":
        if not isinstance(updated_input, dict):
            return PreToolUseDecision(decision="deny", reason=f"PreToolUse hook {hook_key!r} returned rewrite without a dict updated_input.", source=source)
        return PreToolUseDecision(decision="rewrite", reason=reason, updated_input=dict(updated_input), rewritten=True, source=source)
    if decision == "deny":
        return PreToolUseDecision(decision="deny", reason=reason or f"Denied by PreToolUse hook {hook_key!r}.", source=source)
    if updated_input is not None:
        return PreToolUseDecision(decision="deny", reason=f"PreToolUse hook {hook_key!r} returned updated_input with decision='continue'.", source=source)
    return PreToolUseDecision(decision="continue", reason=reason, source=source)


__all__ = [
    "DecisionAction",
    "PinnedCommandHook",
    "PreToolUseDecision",
    "PreToolUseEvent",
    "PreToolUseHookTrustError",
    "compute_hook_sha256",
    "parse_hook_stdout_decision",
]
