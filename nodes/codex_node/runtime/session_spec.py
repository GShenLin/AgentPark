"""Session specification, signatures, and startup parameter helpers for Codex sessions."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import inspect
import json
import os
import threading
from typing import Any

from src.harness.responses_gateway import GatewayLease
from .active_turn import CodexRestartVerificationError, reconcile_restart_recovery
from .app_server_client import CodexAppServerClient, CodexAppServerError
from .dynamic_tools import DynamicToolRegistry
from .turn_controls import (
    ActiveTurnHandle,
    ModelPreferenceGuard,
    PendingModelSwitch,
    PreferenceResolution,
    resolve_hot_model_switch,
)

SESSION_SIGNATURE_VERSION = 1
MODEL_PROVIDER_ID = "agentpark"


def _hash_payload(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class CodexSessionSpec:
    session_key: str
    provider_id: str
    model: str
    command: str
    cwd: str
    sandbox: str
    state_path: str
    developer_instructions: str = ""
    base_instructions: str = ""
    reasoning_effort: str = ""
    reasoning_summary: str = ""
    web_search: str = "disabled"
    approval_policy: str = "never"
    approvals_reviewer: str = ""
    service_tier: str = ""
    mcp_servers: tuple[tuple[str, str], ...] = ()
    isolated_dynamic_tools: bool = False
    ephemeral: bool | None = None
    dynamic_tools_signature: str = ""

    def _structural_payload(self) -> dict[str, Any]:
        return {
            "version": SESSION_SIGNATURE_VERSION,
            "provider_id": self.provider_id,
            "command": os.path.normcase(os.path.abspath(self.command))
            if any(sep in self.command for sep in ("/", "\\"))
            else self.command,
            "cwd": os.path.normcase(os.path.abspath(self.cwd)),
            "sandbox": self.sandbox,
            "developer_instructions": self.developer_instructions,
            "base_instructions": self.base_instructions,
            "web_search": self.web_search,
            "approval_policy": self.approval_policy,
            "approvals_reviewer": self.approvals_reviewer,
            "mcp_servers": list(self.mcp_servers),
            "isolated_dynamic_tools": self.isolated_dynamic_tools,
            "ephemeral": self.ephemeral,
            "dynamic_tools_signature": self.dynamic_tools_signature,
        }

    def structural_signature(self) -> str:
        return _hash_payload(self._structural_payload())

    def signature(self) -> str:
        return _hash_payload(
            {
                **self._structural_payload(),
                "model": self.model,
                "reasoning_effort": self.reasoning_effort,
                "reasoning_summary": self.reasoning_summary,
                "service_tier": self.service_tier,
            }
        )


@dataclass
class _ManagedSession:
    signature: str
    client: CodexAppServerClient
    lease: GatewayLease
    thread_id: str
    turn_lock: threading.Lock
    state_lock: threading.Lock = field(default_factory=threading.Lock)
    pending_resume_thread: dict | None = None
    registered_dynamic_tools: tuple[dict, ...] | None = None
    structural_signature: str = ""
    active_model: str = ""
    active_service_tier: str = ""
    active_reasoning_effort: str = ""
    preference_guard: ModelPreferenceGuard = field(default_factory=ModelPreferenceGuard)
    pending_model_switch: PendingModelSwitch | None = None
    current_turn_handle: ActiveTurnHandle | None = None
    pending_notices: list[dict[str, Any]] = field(default_factory=list)
    isolated_dynamic_tools: bool = False
    hot_switched: bool = False


def build_session_start_kwargs(
    spec: CodexSessionSpec,
    *,
    runtime_model: str,
    lease: GatewayLease,
    effective_effort: str,
    effective_tier: str,
    resume_thread_id: str,
    initial_dynamic_tools: DynamicToolRegistry | None,
) -> tuple[dict[str, object], tuple[dict, ...] | None]:
    """Assemble `thread/start` or `thread/resume` kwargs enforcing isolation constraints."""
    start_kwargs: dict[str, object] = {
        "model": runtime_model,
        "model_provider": MODEL_PROVIDER_ID,
        "provider_config": {
            "name": f"AgentPark Provider {spec.provider_id}",
            "base_url": lease.base_url,
            "experimental_bearer_token": lease.token,
            "wire_api": "responses",
            "requires_openai_auth": False,
            "supports_websockets": False,
        },
        "cwd": spec.cwd,
        "sandbox": spec.sandbox,
        "base_instructions": spec.base_instructions,
        "developer_instructions": spec.developer_instructions,
        "reasoning_effort": effective_effort,
        "web_search": spec.web_search,
        "resume_thread_id": resume_thread_id,
        "mcp_servers": None
        if spec.isolated_dynamic_tools
        else ({name: json.loads(raw) for name, raw in spec.mcp_servers} if spec.mcp_servers else None),
    }
    if spec.reasoning_summary:
        start_kwargs["reasoning_summary"] = spec.reasoning_summary
    if spec.approval_policy and spec.approval_policy != "never":
        start_kwargs["approval_policy"] = spec.approval_policy
    if spec.approvals_reviewer:
        start_kwargs["approvals_reviewer"] = spec.approvals_reviewer
    if effective_tier:
        start_kwargs["service_tier"] = effective_tier
    if spec.isolated_dynamic_tools:
        start_kwargs["isolated_dynamic_tools"] = True
        start_kwargs["ephemeral"] = True
    elif spec.ephemeral is not None:
        start_kwargs["ephemeral"] = bool(spec.ephemeral)

    registered_tools: tuple[dict, ...] | None = None
    if not resume_thread_id:
        if initial_dynamic_tools is not None and initial_dynamic_tools.definitions:
            start_kwargs["dynamic_tools"] = list(initial_dynamic_tools.definitions)
        registered_tools = initial_dynamic_tools.mark_registered() if initial_dynamic_tools is not None else ()
    return start_kwargs, registered_tools


def build_turn_overrides(session: _ManagedSession) -> dict[str, Any] | None:
    if not session.hot_switched:
        return None
    overrides: dict[str, Any] = {}
    if session.active_model:
        overrides["model"] = session.active_model
    if session.active_reasoning_effort:
        overrides["effort"] = session.active_reasoning_effort
    if session.active_service_tier:
        overrides["serviceTier"] = session.active_service_tier
    return overrides or None


def build_turn_call_kwargs(
    fn: Any,
    event_handler: Any,
    cancel_source: object,
    consume_user_inputs: Any,
    on_started: Any,
    turn_overrides: dict[str, Any] | None,
    on_handle: Any,
) -> dict[str, object]:
    kw: dict[str, object] = {
        "event_handler": event_handler,
        "cancel_source": cancel_source,
        "consume_user_inputs": consume_user_inputs,
    }
    params = inspect.signature(fn).parameters
    if "on_turn_started" in params:
        kw["on_turn_started"] = on_started
    if turn_overrides and "turn_overrides" in params:
        kw["turn_overrides"] = turn_overrides
    if "on_handle_changed" in params:
        kw["on_handle_changed"] = on_handle
    return kw


def run_restart_recovery_for_session(
    session: _ManagedSession,
    resume_snapshot: dict | None,
    restart_recovery: object,
) -> str:
    snapshot = resume_snapshot
    if snapshot is None and callable(getattr(session.client, "read_thread", None)):
        try:
            snapshot = session.client.read_thread(session.thread_id)
        except CodexAppServerError as exc:
            raise CodexRestartVerificationError(
                f"Codex restart recovery failed to read thread snapshot: {exc}",
                evidence={"thread_id": session.thread_id, "error": str(exc)},
            ) from exc
    target_turn_id = (
        str(restart_recovery.get("native_turn_id") or restart_recovery.get("turn_id") or "").strip()
        if isinstance(restart_recovery, dict)
        else ""
    )
    expected_thread_id = (
        str(restart_recovery.get("native_thread_id") or "").strip()
        if isinstance(restart_recovery, dict)
        else ""
    )
    return reconcile_restart_recovery(
        snapshot,
        target_turn_id=target_turn_id,
        expected_thread_id=expected_thread_id,
        error_type=CodexRestartVerificationError,
    )


def command_key(command: str) -> str:
    value = str(command or "codex").strip() or "codex"
    if any(separator in value for separator in ("/", "\\")):
        return os.path.normcase(os.path.abspath(value))
    return value.casefold()


def validate_session_spec(spec: CodexSessionSpec) -> None:
    for field_name in ("session_key", "provider_id", "model", "command", "cwd", "sandbox", "state_path"):
        if not str(getattr(spec, field_name) or "").strip():
            raise ValueError(f"Codex session {field_name} is required.")
    if not os.path.isdir(spec.cwd):
        raise ValueError(f"Codex working directory does not exist: {spec.cwd}")


def apply_hot_switch_to_session(
    session: _ManagedSession,
    *,
    model: str,
    service_tier: str | None,
    reasoning_effort: str | None,
    gateway: Any = None,
) -> PreferenceResolution:
    """Resolve and apply a hot model/mode switch on a live Codex session."""
    runtime_model, resolution = resolve_hot_model_switch(
        session.client.request,
        session.preference_guard,
        target_model=model,
        requested_service_tier=service_tier,
        requested_reasoning_effort=reasoning_effort,
    )
    update_model = getattr(gateway, "update_model", None)
    if callable(update_model):
        update_model(session.lease.token, runtime_model)
    with session.state_lock:
        session.active_model = runtime_model
        session.active_service_tier = resolution.effective_service_tier
        session.active_reasoning_effort = resolution.effective_reasoning_effort
        session.hot_switched = True
        session.signature = ""
        if resolution.notices:
            session.pending_notices.extend(resolution.notices)
    return resolution


def queue_pending_switch_on_session(
    session: _ManagedSession,
    *,
    session_key: str,
    model: str | None = None,
    service_tier: str | None = None,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    with session.state_lock:
        prev = session.pending_model_switch
        merged = PendingModelSwitch(
            model=model if model is not None else (prev.model if prev else None),
            service_tier=service_tier if service_tier is not None else (prev.service_tier if prev else None),
            reasoning_effort=reasoning_effort if reasoning_effort is not None else (prev.reasoning_effort if prev else None),
        )
        session.pending_model_switch = merged
        active_model = session.active_model
        paused = dict(session.preference_guard.paused_preferences)
    return {
        "status": "queued_for_next_turn",
        "session_key": session_key,
        "model": merged.model or active_model,
        "service_tier": merged.service_tier,
        "reasoning_effort": merged.reasoning_effort,
        "paused_preferences": paused,
    }


def snapshot_session_preferences(session: _ManagedSession) -> dict[str, Any]:
    with session.state_lock:
        pending = session.pending_model_switch
        return {
            "active_model": session.active_model,
            "active_service_tier": session.active_service_tier,
            "active_reasoning_effort": session.active_reasoning_effort,
            "preference_guard": session.preference_guard.snapshot(),
            "pending_model_switch": (
                {"model": pending.model, "service_tier": pending.service_tier, "reasoning_effort": pending.reasoning_effort}
                if pending is not None
                else None
            ),
        }


__all__ = [
    "CodexSessionSpec",
    "MODEL_PROVIDER_ID",
    "SESSION_SIGNATURE_VERSION",
    "_ManagedSession",
    "apply_hot_switch_to_session",
    "build_session_start_kwargs",
    "build_turn_call_kwargs",
    "build_turn_overrides",
    "command_key",
    "queue_pending_switch_on_session",
    "run_restart_recovery_for_session",
    "snapshot_session_preferences",
    "validate_session_spec",
]
