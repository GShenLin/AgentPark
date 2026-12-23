from __future__ import annotations

# Owns Codex app-server sessions for node executions.
import atexit
import hashlib
import json
import os
import threading
from dataclasses import dataclass, replace
from collections.abc import Callable, Sequence

from .active_turn import CodexRestartVerificationError, find_in_progress_turn, reconcile_restart_recovery
from .app_server_client import CodexAppServerClient, CodexAppServerError
from .capabilities import CodexCapabilityCache, CodexRuntimeCapabilities, probe_codex_capabilities
from .dynamic_tools import CodexDynamicTool, DynamicToolRegistry
from .model_catalog import resolve_codex_runtime_model
from .server_requests import CodexServerRequestHandlers
from src.harness.responses_gateway import HarnessResponsesGateway
from src.harness.responses_gateway import GatewayLease
from .thread_state import (
    clear_active_turn_state,
    read_selected_thread_id,
    write_active_turn_state,
    write_selected_thread_id,
)


SESSION_SIGNATURE_VERSION = 1
MODEL_PROVIDER_ID = "agentpark"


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

    def signature(self) -> str:
        payload = {
            "version": SESSION_SIGNATURE_VERSION,
            "provider_id": self.provider_id,
            "model": self.model,
            "command": os.path.normcase(os.path.abspath(self.command))
            if any(separator in self.command for separator in ("/", "\\"))
            else self.command,
            "cwd": os.path.normcase(os.path.abspath(self.cwd)),
            "sandbox": self.sandbox,
            "developer_instructions": self.developer_instructions,
            "base_instructions": self.base_instructions,
            "reasoning_effort": self.reasoning_effort,
            "reasoning_summary": self.reasoning_summary,
            "web_search": self.web_search,
            "approval_policy": self.approval_policy,
            "approvals_reviewer": self.approvals_reviewer,
            "service_tier": self.service_tier,
            "mcp_servers": list(self.mcp_servers),
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


@dataclass
class _ManagedSession:
    signature: str
    client: CodexAppServerClient
    lease: GatewayLease
    thread_id: str
    turn_lock: threading.Lock
    pending_resume_thread: dict | None = None
    registered_dynamic_tools: tuple[dict, ...] | None = None


class CodexSessionManager:
    _instance: "CodexSessionManager | None" = None
    _instance_lock = threading.Lock()

    def __init__(
        self,
        *,
        gateway: HarnessResponsesGateway | None = None,
        client_factory: Callable[[str], CodexAppServerClient] = CodexAppServerClient,
    ) -> None:
        self._gateway = gateway or HarnessResponsesGateway.instance()
        self._client_factory = client_factory
        self._lock = threading.RLock()
        self._sessions: dict[str, _ManagedSession] = {}
        self._catalog_clients: dict[str, CodexAppServerClient] = {}
        self._capability_cache = CodexCapabilityCache()

    @classmethod
    def instance(cls) -> "CodexSessionManager":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
                atexit.register(cls._instance.close_all)
            return cls._instance

    def prepare(self, spec: CodexSessionSpec) -> None:
        with self._lock:
            self._session_for(spec)

    def is_alive(self, session_key: str) -> bool:
        session = self._sessions.get(session_key)
        return session is not None and session.client.is_alive()

    def run_turn(
        self, spec: CodexSessionSpec, text: str, *, event_handler=None, cancel_source: object = None,
        consume_user_inputs=None, server_request_handlers: CodexServerRequestHandlers | None = None,
        dynamic_tools: Sequence[CodexDynamicTool] | None = None, restart_recovery: object = None, trace_id: str = "",
    ) -> str:
        initial_registry = DynamicToolRegistry(dynamic_tools) if dynamic_tools is not None else None
        with self._lock:
            try:
                session = self._session_for(
                    spec, server_request_handlers=server_request_handlers,
                    initial_dynamic_tools=initial_registry,
                )
            except Exception as exc:
                if restart_recovery is not None:
                    raise CodexRestartVerificationError(
                        f"Codex restart recovery failed to resume session: {exc}",
                        evidence={"stage": "session_resume", "error": f"{type(exc).__name__}: {exc}"},
                    ) from exc
                raise
            turn_registry = (
                DynamicToolRegistry(dynamic_tools or (), registered_definitions=session.registered_dynamic_tools)
                if (dynamic_tools is not None or bool(session.registered_dynamic_tools))
                else None
            )
            effective_handlers = (
                replace(server_request_handlers or CodexServerRequestHandlers(), dynamic_tools=turn_registry)
                if turn_registry is not None
                else server_request_handlers
            )
            session.turn_lock.acquire()
        set_handlers = getattr(session.client, "set_server_request_handlers", None)
        if callable(set_handlers):
            set_handlers(effective_handlers)
        started_turn_id: list[str] = []
        try:
            with self._gateway.observe_requests(session.lease.token, event_handler):
                resume_snapshot = session.pending_resume_thread
                session.pending_resume_thread = None
                if restart_recovery is not None:
                    snapshot = resume_snapshot
                    if snapshot is None and callable(getattr(session.client, "read_thread", None)):
                        try:
                            snapshot = session.client.read_thread(session.thread_id)
                        except CodexAppServerError as exc:
                            raise CodexRestartVerificationError(
                                f"Codex restart recovery failed to read thread snapshot: {exc}",
                                evidence={"thread_id": session.thread_id, "error": str(exc)},
                            ) from exc
                    target_turn_id = ""
                    expected_thread_id = ""
                    if isinstance(restart_recovery, dict):
                        target_turn_id = str(restart_recovery.get("native_turn_id") or restart_recovery.get("turn_id") or "").strip()
                        expected_thread_id = str(restart_recovery.get("native_thread_id") or "").strip()
                    result_text = reconcile_restart_recovery(
                        snapshot, target_turn_id=target_turn_id, expected_thread_id=expected_thread_id,
                        error_type=CodexRestartVerificationError,
                    )
                    # Do NOT clear active_turn_state yet; wait until post-execution durably persists the reply.
                    return result_text

                def _record_started(tid: str) -> None:
                    started_turn_id.append(tid)
                    write_active_turn_state(
                        spec.state_path, thread_id=session.thread_id, turn_id=tid, trace_id=trace_id,
                    )

                import inspect
                reattach_fn = getattr(session.client, "reattach_turn", None)
                if resume_snapshot is not None and callable(reattach_fn):
                    reattach_kwargs: dict[str, object] = {
                        "event_handler": event_handler,
                        "cancel_source": cancel_source,
                        "consume_user_inputs": consume_user_inputs,
                    }
                    if "on_turn_started" in inspect.signature(reattach_fn).parameters:
                        reattach_kwargs["on_turn_started"] = _record_started
                    reattached_text = reattach_fn(session.thread_id, resume_snapshot, text, **reattach_kwargs)
                    if started_turn_id:
                        clear_active_turn_state(spec.state_path, expected_turn_id=started_turn_id[-1])
                    return reattached_text

                run_kwargs: dict[str, object] = {
                    "event_handler": event_handler,
                    "cancel_source": cancel_source,
                    "consume_user_inputs": consume_user_inputs,
                }
                if "on_turn_started" in inspect.signature(session.client.run_turn).parameters:
                    run_kwargs["on_turn_started"] = _record_started
                result_text = session.client.run_turn(session.thread_id, text, **run_kwargs)
                if started_turn_id:
                    clear_active_turn_state(spec.state_path, expected_turn_id=started_turn_id[-1])
                return result_text
        finally:
            if callable(set_handlers):
                set_handlers(None)
            session.turn_lock.release()

    def close_session(self, session_key: str) -> None:
        with self._lock:
            key = str(session_key or "")
            session = self._sessions.get(key)
            if session is not None:
                with session.turn_lock:
                    self._close_session_resources(session)
                self._sessions.pop(key)

    def list_threads(self, command: str) -> list[dict]:
        return self._catalog_client(command).list_threads()

    def read_thread(self, command: str, thread_id: str) -> dict:
        return self._catalog_client(command).read_thread(thread_id)

    def inspect_capabilities(
        self, command: str, *, cli_version: str = "", provider_id: str = "", account_id: str = "",
        workspace_key: str = "", thread_id: str = "", feature_names=None, force_refresh: bool = False,
    ) -> CodexRuntimeCapabilities:
        frozen_names = tuple(feature_names) if feature_names is not None else None
        if not force_refresh:
            cached = self._capability_cache.get(
                executable_path=command, cli_version=cli_version, provider_id=provider_id,
                account_id=account_id, workspace_key=workspace_key, thread_id=thread_id, feature_names=frozen_names,
            )
            if cached is not None:
                return cached
        probe_epoch = self._capability_cache.epoch
        client = self._catalog_client(command)
        caps = probe_codex_capabilities(
            client.request, executable_path=getattr(client, "command", command), cli_version=cli_version,
            provider_id=provider_id, account_id=account_id, workspace_key=workspace_key,
            thread_id=thread_id, feature_names=frozen_names,
        )
        return self._capability_cache.put(
            executable_path=command, capabilities=caps, thread_id=thread_id,
            feature_names=frozen_names, expected_epoch=probe_epoch,
        )

    def invalidate_capabilities(
        self, *, command: str | None = None, cli_version: str | None = None, provider_id: str | None = None,
        account_id: str | None = None, workspace_key: str | None = None, thread_id: str | None = None,
    ) -> int:
        return self._capability_cache.invalidate(
            executable_path=command, cli_version=cli_version, provider_id=provider_id,
            account_id=account_id, workspace_key=workspace_key, thread_id=thread_id,
        )

    def close_all(self) -> None:
        with self._lock:
            for key in list(self._sessions):
                self.close_session(key)
            for key, client in list(self._catalog_clients.items()):
                client.close()
                self._catalog_clients.pop(key)

    def _session_for(
        self, spec: CodexSessionSpec, *, server_request_handlers: CodexServerRequestHandlers | None = None,
        initial_dynamic_tools: DynamicToolRegistry | None = None,
    ) -> _ManagedSession:
        self._validate_spec(spec)
        signature = spec.signature()
        with self._lock:
            current = self._sessions.get(spec.session_key)
            if current is not None and current.signature == signature and current.client.is_alive():
                return current
            if current is not None:
                with current.turn_lock:
                    self._close_session_resources(current)
                self._sessions.pop(spec.session_key, None)
            create_kwargs: dict[str, object] = {}
            if server_request_handlers is not None:
                create_kwargs["server_request_handlers"] = server_request_handlers
            if initial_dynamic_tools is not None:
                create_kwargs["initial_dynamic_tools"] = initial_dynamic_tools
            session = self._create_session(spec, signature, **create_kwargs)
            self._sessions[spec.session_key] = session
            return session

    def _create_session(
        self, spec: CodexSessionSpec, signature: str, *, server_request_handlers: CodexServerRequestHandlers | None = None,
        initial_dynamic_tools: DynamicToolRegistry | None = None,
    ) -> _ManagedSession:
        lease = self._gateway.register(spec.provider_id, model=spec.model)
        client: CodexAppServerClient | None = None
        try:
            client = self._client_factory(spec.command)
            set_handlers = getattr(client, "set_server_request_handlers", None)
            if callable(set_handlers) and server_request_handlers is not None:
                set_handlers(server_request_handlers)
            model_selection = resolve_codex_runtime_model(
                client.request,
                spec.model,
                reasoning_effort=spec.reasoning_effort,
            )
            resume_thread_id = read_selected_thread_id(spec.state_path)
            start_kwargs: dict[str, object] = {
                "model": model_selection.runtime_model,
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
                "reasoning_effort": spec.reasoning_effort,
                "web_search": spec.web_search,
                "resume_thread_id": resume_thread_id,
                "mcp_servers": {name: json.loads(raw) for name, raw in spec.mcp_servers} if spec.mcp_servers else None,
            }
            if spec.reasoning_summary:
                start_kwargs["reasoning_summary"] = spec.reasoning_summary
            if spec.approval_policy and spec.approval_policy != "never":
                start_kwargs["approval_policy"] = spec.approval_policy
            if spec.approvals_reviewer:
                start_kwargs["approvals_reviewer"] = spec.approvals_reviewer
            if spec.service_tier:
                start_kwargs["service_tier"] = spec.service_tier
            registered_tools: tuple[dict, ...] | None = None
            if not resume_thread_id:
                if initial_dynamic_tools is not None and initial_dynamic_tools.definitions:
                    start_kwargs["dynamic_tools"] = list(initial_dynamic_tools.definitions)
                registered_tools = initial_dynamic_tools.mark_registered() if initial_dynamic_tools is not None else ()
            start_with_result = getattr(client, "start_thread_with_result", None)
            pending_resume_thread: dict | None = None
            if callable(start_with_result):
                started = start_with_result(**start_kwargs)
                thread_id = started.thread_id
                if resume_thread_id and find_in_progress_turn(started.thread) is not None:
                    pending_resume_thread = started.thread
            else:
                thread_id = client.start_thread(**start_kwargs)
            write_selected_thread_id(spec.state_path, thread_id)
            return _ManagedSession(
                signature=signature, client=client, lease=lease, thread_id=thread_id,
                turn_lock=threading.Lock(), pending_resume_thread=pending_resume_thread,
                registered_dynamic_tools=registered_tools,
            )
        except Exception:
            if client is not None:
                client.close()
            self._gateway.release(lease.token)
            raise

    def _close_session_resources(self, session: _ManagedSession) -> None:
        session.client.close()
        self._gateway.release(session.lease.token)

    def _catalog_client(self, command: str) -> CodexAppServerClient:
        command_key = _command_key(command)
        with self._lock:
            current = self._catalog_clients.get(command_key)
            if current is not None and current.is_alive():
                return current
            if current is not None:
                current.close()
            client = self._client_factory(command)
            self._catalog_clients[command_key] = client
            return client

    @staticmethod
    def _validate_spec(spec: CodexSessionSpec) -> None:
        for field_name in ("session_key", "provider_id", "model", "command", "cwd", "sandbox", "state_path"):
            if not str(getattr(spec, field_name) or "").strip():
                raise ValueError(f"Codex session {field_name} is required.")
        if not os.path.isdir(spec.cwd):
            raise ValueError(f"Codex working directory does not exist: {spec.cwd}")


def _command_key(command: str) -> str:
    value = str(command or "codex").strip() or "codex"
    if any(separator in value for separator in ("/", "\\")):
        return os.path.normcase(os.path.abspath(value))
    return value.casefold()


__all__ = ["CodexSessionManager", "CodexSessionSpec"]
