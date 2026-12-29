"""Resident CLI adapter ownership: configuration, provider lease, and native child.

The node process manager serializes lifecycle operations. Conversation files live
outside this object and survive close(), configuration changes and host restarts.
"""
from __future__ import annotations

from dataclasses import asdict, is_dataclass
import hashlib
import json
import logging
import os
from pathlib import Path

from src.harness.config import load_cli_request
from src.harness.contracts import AcpStatePersistError, HarnessDetachRequested, HarnessTurnError
from src.process_broker import (
    BrokerCommitUncertainError,
    BrokerConflictError,
    BrokerStaleWriterError,
    BrokerStreamDisconnectedError,
    BrokerUnavailableError,
)
from src.harness.events import HarnessEvents
from src.harness.execution import execution_session
from src.harness.install_manager import command_argv, install_root
from src.harness.node_runtime import configure_node_environment
from src.harness.registry import descriptor
from src.harness.responses_gateway import HarnessResponsesGateway


def _json_signature_default(value):
    if isinstance(value, Path):
        return str(value.resolve())
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    return repr(value)


class ResidentCliAdapter:
    harness_id = ""
    uses_provider_gateway = True

    def __init__(self):
        self.client = None
        self.lease = None
        self.signature = None
        self._pending_signature = None
        self._pending_context = None
        self.superseded_process_id = ""
        self.owned_broker_process_id = ""
        self.owned_broker_generation: int | None = None
        self.pending_claim: tuple[str, int, str] | None = None

    @staticmethod
    def broker_signature_hash(signature) -> str:
        encoded = json.dumps(
            signature,
            default=_json_signature_default,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def options(self, context):
        return None

    def launch_config(self, request, context):
        return command_argv(self.harness_id), self.options(context)

    def is_alive(self):
        return self.client is not None and self.client.is_alive()

    def prepare(self, context):
        request = load_cli_request(self.harness_id, context)
        argv, options = self.launch_config(request, context)
        mcp_fingerprint = ""
        if self.harness_id == "acp_agent":
            from src.mcp.harness_bridge import acp_mcp_config_fingerprint
            mcp_fingerprint = acp_mcp_config_fingerprint(request)
        signature = (
            request.binding,
            request.auth_mode,
            request.native_model,
            request.connect_agentpark_mcp,
            request.mcp_servers,
            mcp_fingerprint,
            request.session_id,
            request.cwd,
            request.state_dir,
            request.instruction,
            request.reasoning_effort,
            request.permission_mode,
            request.remote_enabled,
            request.remote_worker_id,
            request.remote_working_path,
            request.session_id,
            request.active_group_dispatch_id,
            request.group_graph_dir,
            request.group_id,
            tuple(argv),
            options,
        )
        if self.client is not None and getattr(self.client, "broker_superseded", False):
            self.superseded_process_id = str(getattr(self.client, "broker_process_id", "") or self.superseded_process_id)
            self.detach(ack_cursor=False, clear_ownership=True)
            raise BrokerStaleWriterError("Broker writer ownership was superseded by another control plane.")
        if self.client is not None and getattr(self.client, "broker_stream_lost", False):
            # Transport stream dropped while the Broker child may still be alive: detach locally
            # while KEEPING owned_broker_process_id/generation so open() CAS-verifies ownership.
            self.detach(ack_cursor=False, clear_ownership=False)
        if self.signature != signature or not self.is_alive():
            if self.client is not None or self.lease is not None:
                self.close()
            request.state_dir.mkdir(parents=True, exist_ok=True)
            env = os.environ.copy()
            installation_id = self.harness_id
            if self.harness_id == "acp_agent" and isinstance(options, tuple) and options:
                from src.harness.acp_targets import TARGETS
                installation_id = TARGETS[options[0]].installation
            if installation_id != "acp_agent" and descriptor(installation_id).installation == "npm":
                configure_node_environment(env)
            if request.auth_mode == "provider" and self.uses_provider_gateway:
                if request.binding is None:
                    raise ValueError(f"Harness {self.harness_id} requires a provider binding in provider auth mode.")
                self.lease = HarnessResponsesGateway.instance().register(
                    request.binding.provider_id,
                    model=request.binding.model_id,
                    reasoning_effort=request.reasoning_effort
                    if self.harness_id in {"minimax_code", "opencode", "antigravity"} else "",
                )
                env["AGENTPARK_HARNESS_TOKEN"] = self.lease.token
            if self.harness_id == "minimax_code":
                env.setdefault("NODE_COMPILE_CACHE", str(install_root(self.harness_id) / "compile-cache"))
            try:
                # Subclasses assign the child before their handshake so failed
                # initialization is always closed, with its gateway lease.
                self._pending_signature = signature
                self._pending_context = context
                self.open(request, argv, env, options,
                          HarnessEvents(self.harness_id, request.provider_label, None))
                self.signature = signature
            except BrokerStaleWriterError:
                if self.client is not None:
                    self.superseded_process_id = str(
                        getattr(self.client, "broker_process_id", "") or self.superseded_process_id
                    )
                elif self.owned_broker_process_id and not self.superseded_process_id:
                    self.superseded_process_id = self.owned_broker_process_id
                self.detach(ack_cursor=False, clear_ownership=True)
                raise
            except (
                BrokerCommitUncertainError,
                BrokerConflictError,
                BrokerStreamDisconnectedError,
                BrokerUnavailableError,
                AcpStatePersistError,
            ):
                self.detach(ack_cursor=False, clear_ownership=False)
                raise
            except HarnessDetachRequested:
                self.detach(ack_cursor=True, clear_ownership=True)
                raise
            except BaseException:
                # Only close if we own a client; if Broker attach failed while preserving
                # an alive remote process, self.client is already None.
                if self.client is not None:
                    self.close()
                elif self.lease is not None:
                    HarnessResponsesGateway.instance().release(self.lease.token)
                    self.lease = None
                self.signature = None
                raise
            finally:
                self._pending_signature = None
                self._pending_context = None
        return request

    def run(self, text, context):
        request = self.prepare(context)
        with execution_session(self.harness_id, request.provider_label, request, context) as events:
            self.client.set_cancel_source(request.cancel_source)
            set_detach = getattr(self.client, "set_detach_source", None)
            if callable(set_detach):
                set_detach(context.values.get("detach_event"))
            if self.harness_id == "acp_agent":
                self._flush_pending_acp_controls(context.node_directory, phase="before_turn")
            try:
                result = self.turn(text, request, events)
                if self.harness_id == "acp_agent" and self.is_alive():
                    self._flush_pending_acp_controls(context.node_directory, phase="after_turn")
                return result
            except BrokerStaleWriterError:
                if self.client is not None:
                    self.superseded_process_id = str(
                        getattr(self.client, "broker_process_id", "") or self.superseded_process_id
                    )
                elif self.owned_broker_process_id and not self.superseded_process_id:
                    self.superseded_process_id = self.owned_broker_process_id
                self.detach(ack_cursor=False, clear_ownership=True)
                raise
            except (
                BrokerCommitUncertainError,
                BrokerConflictError,
                BrokerStreamDisconnectedError,
                BrokerUnavailableError,
                AcpStatePersistError,
            ):
                self.detach(ack_cursor=False, clear_ownership=False)
                raise
            except HarnessDetachRequested:
                self.detach(ack_cursor=True, clear_ownership=True)
                raise
            except HarnessTurnError:
                if (
                    not self.is_alive()
                    or not getattr(self.client, "protocol_clean", True)
                    or getattr(self.client, "primary_request_active", False)
                ):
                    self.close()
                raise
            except BaseException:
                self.close()
                raise

    def detach(self, *, ack_cursor: bool = True, clear_ownership: bool = True):
        if self.client is not None:
            detach_fn = getattr(self.client, "detach", None)
            if callable(detach_fn):
                try:
                    detach_fn(ack_cursor=ack_cursor)
                except TypeError:
                    detach_fn()
            else:
                self.client.close()
            self.client = None
        if self.lease is not None:
            HarnessResponsesGateway.instance().release(self.lease.token)
            self.lease = None
        self.signature = None
        if clear_ownership:
            self.owned_broker_process_id = ""
            self.owned_broker_generation = None
            self.pending_claim = None

    def close(self, *, clear_ownership: bool = False):
        had_client = self.client is not None
        if self.client is not None:
            self.client.close()
            self.client = None
        if self.lease is not None:
            HarnessResponsesGateway.instance().release(self.lease.token)
            self.lease = None
        self.signature = None
        if had_client or clear_ownership:
            self.owned_broker_process_id = ""
            self.owned_broker_generation = None
            self.pending_claim = None

    def _flush_pending_acp_controls(self, session_dir: str, *, phase: str) -> None:
        if not session_dir or not callable(getattr(self, "set_control", None)):
            return
        from src.web_backend.acp_session_api import apply_pending_acp_controls_to_adapter
        try:
            apply_pending_acp_controls_to_adapter(session_dir, self)
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Deferred ACP control flush (%s) failed for %s: %s", phase, session_dir, exc,
            )

    def open(self, request, argv, env, options, events):
        raise NotImplementedError

    def turn(self, text, request, events):
        raise NotImplementedError
