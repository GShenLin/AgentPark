from __future__ import annotations

# Owns Codex app-server sessions for node executions.
import atexit
from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
import threading
from typing import Any

from src.harness.responses_gateway import HarnessResponsesGateway
from .active_turn import CodexRestartVerificationError, find_in_progress_turn
from .app_server_client import CodexAppServerClient
from .capabilities import CodexCapabilityCache, CodexRuntimeCapabilities, probe_codex_capabilities
from .catalog_notifications import (
    CATALOG_NOTIFICATION_METHODS, NotificationObserverRegistry, parse_plugin_list_payload,
)
from .dynamic_tools import CodexDynamicTool, DynamicToolRegistry
from .model_catalog import resolve_codex_runtime_model
from .server_requests import CodexServerRequestHandlers
from .session_spec import (
    CodexSessionSpec, MODEL_PROVIDER_ID, SESSION_SIGNATURE_VERSION, _ManagedSession,
    apply_hot_switch_to_session, build_session_start_kwargs, build_turn_call_kwargs,
    build_turn_overrides, command_key, queue_pending_switch_on_session,
    run_restart_recovery_for_session, snapshot_session_preferences, validate_session_spec,
)
from .thread_state import (
    clear_active_turn_state, read_selected_thread_id, write_active_turn_state, write_selected_thread_id,
)
from .turn_controls import ActiveTurnHandle, ModelPreferenceGuard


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
        self._key_locks: dict[str, threading.RLock] = {}
        self._sessions: dict[str, _ManagedSession] = {}
        self._catalog_clients: dict[str, CodexAppServerClient] = {}
        self._capability_cache = CodexCapabilityCache()
        self._catalog_observers = NotificationObserverRegistry()

    @classmethod
    def instance(cls) -> "CodexSessionManager":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
                atexit.register(cls._instance.close_all)
            return cls._instance

    def subscribe_catalog_updates(
        self, callback: Callable[[str, dict[str, Any]], None], *, methods: Iterable[str] | None = None,
    ) -> Callable[[], None]:
        return self._catalog_observers.subscribe(callback, methods=methods)

    def prepare(self, spec: CodexSessionSpec, *, initial_dynamic_tools: DynamicToolRegistry | None = None) -> None:
        self._session_for(spec, initial_dynamic_tools=initial_dynamic_tools)

    def is_alive(self, session_key: str) -> bool:
        with self._lock:
            session = self._sessions.get(session_key)
        return session is not None and session.client.is_alive()

    def get_active_turn_handle(self, session_key: str) -> ActiveTurnHandle | None:
        with self._lock:
            session = self._sessions.get(session_key)
        if session is None:
            return None
        with session.state_lock:
            return session.current_turn_handle

    def get_preference_state(self, session_key: str) -> dict[str, Any]:
        with self._lock:
            session = self._sessions.get(session_key)
        if session is None:
            raise KeyError(f"Unknown Codex session: {session_key}")
        return snapshot_session_preferences(session)

    def queue_model_switch(
        self, session_key: str, *, model: str | None = None,
        service_tier: str | None = None, reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        """Switch model/mode immediately when idle, or queue cleanly for the next turn while inflight."""
        with self._lock:
            session = self._sessions.get(session_key)
        if session is None or not session.client.is_alive():
            raise RuntimeError(f"Codex session {session_key!r} is not active.")
        if session.isolated_dynamic_tools:
            raise ValueError("Cannot hot-switch model on an isolatedDynamicTools Codex session.")
        if not session.turn_lock.acquire(blocking=False):
            return queue_pending_switch_on_session(
                session, session_key=session_key, model=model,
                service_tier=service_tier, reasoning_effort=reasoning_effort,
            )
        try:
            res = apply_hot_switch_to_session(
                session, model=model or session.active_model,
                service_tier=service_tier, reasoning_effort=reasoning_effort, gateway=self._gateway,
            )
            return {
                "status": "applied", "session_key": session_key, "model": session.active_model,
                "effective_service_tier": res.effective_service_tier,
                "effective_reasoning_effort": res.effective_reasoning_effort,
                "paused_preferences": dict(res.paused_preferences),
                "resumed_preferences": dict(res.resumed_preferences),
                "notices": list(res.notices),
            }
        finally:
            session.turn_lock.release()

    def run_turn(
        self, spec: CodexSessionSpec, text: str, *, event_handler=None, cancel_source: object = None,
        consume_user_inputs=None, server_request_handlers: CodexServerRequestHandlers | None = None,
        dynamic_tools: Sequence[CodexDynamicTool] | None = None, restart_recovery: object = None, trace_id: str = "",
    ) -> str:
        initial_registry = DynamicToolRegistry(dynamic_tools) if dynamic_tools is not None else None
        try:
            session = self._session_for(
                spec, server_request_handlers=server_request_handlers, initial_dynamic_tools=initial_registry,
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
            with session.state_lock:
                pending = session.pending_model_switch
                session.pending_model_switch = None
            if pending is not None:
                apply_hot_switch_to_session(
                    session, model=pending.model or session.active_model or spec.model,
                    service_tier=pending.service_tier, reasoning_effort=pending.reasoning_effort, gateway=self._gateway,
                )
            with session.state_lock:
                notices_to_emit = list(session.pending_notices)
                session.pending_notices.clear()
            if notices_to_emit and callable(event_handler):
                for notice in notices_to_emit:
                    event_handler({"method": "warning", "params": {"message": notice["message"], **notice}})

            with self._gateway.observe_requests(session.lease.token, event_handler):
                resume_snapshot = session.pending_resume_thread
                session.pending_resume_thread = None
                if restart_recovery is not None:
                    return run_restart_recovery_for_session(session, resume_snapshot, restart_recovery)

                def _record_started(tid: str) -> None:
                    started_turn_id.append(tid)
                    if not session.isolated_dynamic_tools:
                        write_active_turn_state(spec.state_path, thread_id=session.thread_id, turn_id=tid, trace_id=trace_id)

                def _record_handle(handle: ActiveTurnHandle | None) -> None:
                    with session.state_lock:
                        session.current_turn_handle = handle

                overrides = build_turn_overrides(session)
                reattach_fn = getattr(session.client, "reattach_turn", None)
                if resume_snapshot is not None and callable(reattach_fn):
                    kw = build_turn_call_kwargs(
                        reattach_fn, event_handler, cancel_source, consume_user_inputs,
                        _record_started, overrides, _record_handle,
                    )
                    reattached_text = reattach_fn(session.thread_id, resume_snapshot, text, **kw)
                    if started_turn_id and not session.isolated_dynamic_tools:
                        clear_active_turn_state(spec.state_path, expected_turn_id=started_turn_id[-1])
                    return reattached_text

                kw = build_turn_call_kwargs(
                    session.client.run_turn, event_handler, cancel_source, consume_user_inputs,
                    _record_started, overrides, _record_handle,
                )
                result_text = session.client.run_turn(session.thread_id, text, **kw)
                if started_turn_id and not session.isolated_dynamic_tools:
                    clear_active_turn_state(spec.state_path, expected_turn_id=started_turn_id[-1])
                return result_text
        finally:
            with session.state_lock:
                active_handle = session.current_turn_handle
                session.current_turn_handle = None
            if active_handle is not None:
                active_handle.expire("run_turn_exit")
            if callable(set_handlers):
                set_handlers(None)
            session.turn_lock.release()

    def _session_key_lock(self, session_key: str) -> threading.RLock:
        key = str(session_key or "")
        with self._lock:
            return self._key_locks.setdefault(key, threading.RLock())

    def close_session(self, session_key: str) -> None:
        key = str(session_key or "")
        with self._session_key_lock(key):
            with self._lock:
                session = self._sessions.get(key)
            if session is not None:
                with session.turn_lock:
                    self._close_session_resources(session)
                with self._lock:
                    if self._sessions.get(key) is session:
                        self._sessions.pop(key, None)

    def list_threads(self, command: str) -> list[dict]: return self._catalog_client(command).list_threads()
    def list_plugins(self, command: str) -> list[dict[str, Any]]: return self._catalog_client(command).list_plugins()
    def read_thread(self, command: str, thread_id: str) -> dict: return self._catalog_client(command).read_thread(thread_id)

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
        probe_epoch, client = self._capability_cache.epoch, self._catalog_client(command)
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
            session_keys = list(self._sessions)
            catalog_items = list(self._catalog_clients.items())
            self._catalog_clients.clear()
        for key in session_keys:
            self.close_session(key)
        for _, client in catalog_items:
            client.close()

    def _session_for(
        self, spec: CodexSessionSpec, *, server_request_handlers: CodexServerRequestHandlers | None = None,
        initial_dynamic_tools: DynamicToolRegistry | None = None,
    ) -> _ManagedSession:
        validate_session_spec(spec)
        signature = spec.signature()
        structural = spec.structural_signature()
        with self._session_key_lock(spec.session_key):
            with self._lock:
                current = self._sessions.get(spec.session_key)
            if current is not None and current.signature == signature and current.client.is_alive():
                return current
            if (
                current is not None and current.client.is_alive()
                and current.structural_signature == structural
                and not spec.isolated_dynamic_tools and not current.isolated_dynamic_tools
            ):
                with current.turn_lock:
                    if current.client.is_alive():
                        apply_hot_switch_to_session(
                            current, model=spec.model, service_tier=spec.service_tier,
                            reasoning_effort=spec.reasoning_effort, gateway=self._gateway,
                        )
                        with current.state_lock:
                            current.signature = signature
                        return current
            if current is not None:
                with current.turn_lock:
                    self._close_session_resources(current)
                with self._lock:
                    if self._sessions.get(spec.session_key) is current:
                        self._sessions.pop(spec.session_key, None)
            create_kwargs: dict[str, object] = {}
            if server_request_handlers is not None:
                create_kwargs["server_request_handlers"] = server_request_handlers
            if initial_dynamic_tools is not None:
                create_kwargs["initial_dynamic_tools"] = initial_dynamic_tools
            session = self._create_session(spec, signature, **create_kwargs)
            with self._lock:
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
            self._attach_catalog_notifications(client, spec.command)
            set_handlers = getattr(client, "set_server_request_handlers", None)
            if callable(set_handlers) and server_request_handlers is not None:
                set_handlers(server_request_handlers)
            model_selection = resolve_codex_runtime_model(client.request, spec.model, reasoning_effort=spec.reasoning_effort)
            guard = ModelPreferenceGuard(preferred_service_tier=spec.service_tier, preferred_reasoning_effort=spec.reasoning_effort)
            effective_tier, effective_effort, notices = spec.service_tier, spec.reasoning_effort, []
            if model_selection.descriptor is not None and spec.service_tier:
                resolution = guard.resolve_for_model(model_selection.descriptor)
                effective_tier, effective_effort, notices = resolution.effective_service_tier, resolution.effective_reasoning_effort or spec.reasoning_effort, list(resolution.notices)
            resume_thread_id = "" if spec.isolated_dynamic_tools else read_selected_thread_id(spec.state_path)
            start_kwargs, registered_tools = build_session_start_kwargs(
                spec, runtime_model=model_selection.runtime_model, lease=lease, effective_effort=effective_effort,
                effective_tier=effective_tier, resume_thread_id=resume_thread_id,
                initial_dynamic_tools=initial_dynamic_tools,
            )
            start_with_result = getattr(client, "start_thread_with_result", None)
            pending_resume_thread: dict | None = None
            if callable(start_with_result):
                started = start_with_result(**start_kwargs)
                thread_id = started.thread_id
                if resume_thread_id and find_in_progress_turn(started.thread) is not None:
                    pending_resume_thread = started.thread
            else:
                thread_id = client.start_thread(**start_kwargs)
            if not spec.isolated_dynamic_tools:
                write_selected_thread_id(spec.state_path, thread_id)
            return _ManagedSession(
                signature=signature, client=client, lease=lease, thread_id=thread_id, turn_lock=threading.Lock(),
                pending_resume_thread=pending_resume_thread, registered_dynamic_tools=registered_tools,
                structural_signature=spec.structural_signature(), active_model=model_selection.runtime_model,
                active_service_tier=effective_tier, active_reasoning_effort=effective_effort,
                preference_guard=guard, pending_notices=notices, isolated_dynamic_tools=spec.isolated_dynamic_tools,
            )
        except Exception:
            if client is not None:
                client.close()
            self._gateway.release(lease.token)
            raise

    def _attach_catalog_notifications(self, client: Any, command: str) -> None:
        subscribe = getattr(client, "subscribe_notifications", None)
        if not callable(subscribe):
            return
        def _on_notification(method: str, params: dict[str, Any]) -> None:
            if method in {"model/list/changed", "skills/changed"}:
                self.invalidate_capabilities(command=command)
            event_payload: dict[str, Any] = {"command": command, "params": params}
            if method.startswith("plugin/list"):
                event_payload["plugins"] = parse_plugin_list_payload(params)
            self._catalog_observers.dispatch(method, event_payload)
        subscribe(_on_notification, methods=CATALOG_NOTIFICATION_METHODS)

    def _close_session_resources(self, session: _ManagedSession) -> None:
        session.client.close()
        self._gateway.release(session.lease.token)

    def _catalog_client(self, command: str) -> CodexAppServerClient:
        key = command_key(command)
        with self._lock:
            current = self._catalog_clients.get(key)
            if current is not None and current.is_alive():
                return current
            if current is not None:
                current.close()
            client = self._client_factory(command)
            self._attach_catalog_notifications(client, command)
            self._catalog_clients[key] = client
            return client


__all__ = ["CodexSessionManager", "CodexSessionSpec", "MODEL_PROVIDER_ID", "SESSION_SIGNATURE_VERSION", "_ManagedSession"]
