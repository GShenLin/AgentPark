"""Process pool managing shared multiplexed ACP child processes across nodes and sessions."""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import queue
import sys
import threading
import time
from typing import Any
import uuid

from src.process_broker import (
    BrokerBufferGapError,
    BrokerConflictError,
    BrokerStaleWriterError,
    get_workspace_process_broker,
)
from src.process_broker.workspace import resolve_broker_workspace_root
from .acp_client import AcpClient, AcpRemoteError
from .acp_controls import initialize, supports_steering
from .acp_mux import AcpSharedProcess
from .acp_protocol import ACP_PROTOCOL_V1, negotiate_initialize
from .acp_targets import TARGETS
from .install_manager import install_root, runtime_installations, runtime_lease
from .jsonl_process import JsonlProcess
from .registry import UNMANAGED_INSTALLATIONS, descriptor

_ENV_FINGERPRINT_PREFIXES = (
    "ANTIGRAVITY_",
    "AGY_",
    "AGENTPARK_",
)
_ENV_FINGERPRINT_KEYS = frozenset({
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "CODEX_PATH",
    "HOME",
    "USERPROFILE",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "APPDATA",
    "LOCALAPPDATA",
})


def _env_fingerprint(env: dict[str, str]) -> str:
    relevant = {
        key: env[key]
        for key in sorted(env)
        if key in _ENV_FINGERPRINT_KEYS or key.startswith(_ENV_FINGERPRINT_PREFIXES)
    }
    encoded = json.dumps(relevant, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_shared_pool_identity(
    *,
    target_id: str,
    argv: list[str] | tuple[str, ...],
    client_capabilities: dict[str, Any],
    env: dict[str, str],
) -> tuple[str, str]:
    payload = {
        "schema": "acp_shared_v1",
        "target_id": target_id,
        "argv": list(argv),
        "client_capabilities": client_capabilities,
        "env_hash": _env_fingerprint(env),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    sig_hash = hashlib.sha256(encoded).hexdigest()
    process_key = f"acp_shared:{target_id}:{sig_hash[:24]}"
    return process_key, sig_hash


def _resolve_shared_spawn_cwd(fallback_cwd: str) -> str:
    try:
        root = resolve_broker_workspace_root()
        if root and os.path.isdir(root):
            return os.path.abspath(root)
    except Exception:
        pass
    return os.path.abspath(fallback_cwd)


def _settle_shared_broker_inflight(
    transport: JsonlProcess,
    *,
    inflight: dict[str, str],
    active_sessions: list[dict[str, Any]],
    timeout: float = 15.0,
) -> list[int]:
    """Cancel and drain any RPCs left inflight on a shared ACP process across a server restart."""
    pending_ids = {int(raw_id): str(method or "") for raw_id, method in inflight.items()}
    if not pending_ids:
        return []
    completed: list[int] = []
    started = time.monotonic()
    deadline = started + max(0.2, float(timeout))
    cancel_at = started + 0.05
    cancel_sent = False
    prompt_pending = any(method == "session/prompt" for method in pending_ids.values())
    draining_backlog = True
    session_ids = [
        str(item.get("acp_session_id") or "").strip()
        for item in active_sessions
        if isinstance(item, dict) and str(item.get("acp_session_id") or "").strip()
    ]

    while pending_ids:
        now = time.monotonic()
        remaining = deadline - now
        if remaining <= 0:
            raise RuntimeError(
                f"Interrupted shared ACP request(s) {sorted(pending_ids)} did not settle within {timeout:g}s."
            )
        if not cancel_sent and prompt_pending and (not draining_backlog or now >= cancel_at):
            for sid in session_ids:
                transport.send({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}})
            cancel_sent = True
        try:
            value = transport.pop_inbox(nowait=True) if draining_backlog else transport.pop_inbox(timeout=min(0.05, remaining))
        except queue.Empty:
            if draining_backlog:
                draining_backlog = False
                continue
            if transport.closed.is_set() or not transport.is_alive():
                raise RuntimeError("Shared ACP child exited while settling interrupted request(s).")
            continue
        if value is None:
            raise RuntimeError("Shared ACP child exited before settling interrupted request(s).")
        if isinstance(value, Exception):
            raise value
        if not isinstance(value, dict) or value.get("jsonrpc") != "2.0":
            raise ValueError("ACP stdout must contain JSON-RPC 2.0 objects.")
        if "method" in value:
            if "id" in value:
                if value["method"] == "session/request_permission":
                    transport.send({"jsonrpc": "2.0", "id": value["id"], "result": {"outcome": {"outcome": "cancelled"}}})
                else:
                    transport.send({
                        "jsonrpc": "2.0",
                        "id": value["id"],
                        "error": {"code": -32000, "message": "Client restarted; interrupted request cancelled"},
                    })
            transport.commit_applied_seq()
            continue
        msg_id = value.get("id")
        if isinstance(msg_id, int) and msg_id in pending_ids:
            pending_ids.pop(msg_id, None)
            completed.append(msg_id)
            transport.commit_applied_seq()
            continue
        transport.commit_applied_seq()
    return completed


def _initialize_transport(
    transport: JsonlProcess,
    *,
    client_capabilities: dict[str, Any],
) -> tuple[dict[str, Any], list[int], int]:
    """Run ACP v2-first initialize on a freshly opened raw JsonlProcess before starting the mux dispatcher."""
    seq = 0
    completed_ids: list[int] = []

    def send_initialize(params: dict[str, Any]) -> dict[str, Any]:
        nonlocal seq
        seq += 1
        req_id = seq
        transport.send_broker_rpc(
            req_id,
            "initialize",
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "initialize",
                "params": params,
            },
        )
        while True:
            message = transport.receive(auto_commit=False)
            if message.get("jsonrpc") != "2.0":
                raise ValueError("ACP stdout must contain JSON-RPC 2.0 objects.")
            if "method" in message:
                transport.commit_applied_seq()
                continue
            if message.get("id") == req_id:
                transport.commit_applied_seq()
                completed_ids.append(req_id)
                if "error" in message:
                    raise AcpRemoteError("initialize", message["error"])
                result = message.get("result")
                if not isinstance(result, dict):
                    raise ValueError("ACP initialize result must be an object.")
                return result
            raise ValueError(f"Unexpected ACP response id {message.get('id')!r} during initialize.")

    negotiated = negotiate_initialize(
        send_initialize,
        client_capabilities=client_capabilities,
        client_name="agentpark",
        client_version="1",
    )
    return {
        "protocol_version": negotiated.protocol_version,
        "capabilities": negotiated.capabilities,
        "steering_supported": negotiated.steering_supported,
        "tool_call_cancel_supported": negotiated.tool_call_cancel_supported,
        "tool_call_cancel_reason_supported": negotiated.tool_call_cancel_reason_supported,
        "prompt_capabilities": negotiated.prompt_capabilities,
        "raw_response": negotiated.raw_response,
    }, completed_ids, seq


class AcpSharedProcessPool:
    """Singleton pool owning shared multiplexed ACP processes."""

    _instance: AcpSharedProcessPool | None = None
    _instance_lock = threading.RLock()

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._key_locks: dict[str, threading.Lock] = {}
        self._processes: dict[str, AcpSharedProcess] = {}

    @classmethod
    def instance(cls) -> AcpSharedProcessPool:
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def _lock_for_key(self, pool_key: str) -> threading.Lock:
        with self._lock:
            lock = self._key_locks.get(pool_key)
            if lock is None:
                lock = self._key_locks[pool_key] = threading.Lock()
            return lock

    def _on_process_dead(self, proc: AcpSharedProcess) -> None:
        with self._lock:
            if self._processes.get(proc.pool_key) is proc:
                self._processes.pop(proc.pool_key, None)

    def acquire(
        self,
        *,
        target_id: str,
        argv: list[str],
        cwd: str,
        env: dict[str, str],
        client_capabilities: dict[str, Any],
        cancel_source: object = None,
    ) -> AcpSharedProcess:
        pool_key, sig_hash = build_shared_pool_identity(
            target_id=target_id,
            argv=argv,
            client_capabilities=client_capabilities,
            env=env,
        )
        with self._lock:
            existing = self._processes.get(pool_key)
            if existing is not None and existing.is_alive():
                existing.touch()
                return existing

        key_lock = self._lock_for_key(pool_key)
        with key_lock:
            with self._lock:
                existing = self._processes.get(pool_key)
                if existing is not None and existing.is_alive():
                    existing.touch()
                    return existing
                if existing is not None:
                    self._processes.pop(pool_key, None)

            proc = self._open_or_attach(
                pool_key=pool_key,
                sig_hash=sig_hash,
                target_id=target_id,
                argv=argv,
                cwd=cwd,
                env=env,
                client_capabilities=client_capabilities,
                cancel_source=cancel_source,
            )
            with self._lock:
                self._processes[pool_key] = proc
            return proc

    def _open_or_attach(
        self,
        *,
        pool_key: str,
        sig_hash: str,
        target_id: str,
        argv: list[str],
        cwd: str,
        env: dict[str, str],
        client_capabilities: dict[str, Any],
        cancel_source: object = None,
    ) -> AcpSharedProcess:
        primary_install = TARGETS[target_id].installation
        installations = runtime_installations(primary_install)
        lock_paths = [
            str(install_root(item).parent / f"{item}.lock")
            for item in installations
            if descriptor(item).installation not in UNMANAGED_INSTALLATIONS
        ]
        spawn_cwd = _resolve_shared_spawn_cwd(cwd)
        broker = get_workspace_process_broker()

        with runtime_lease(primary_install) as leases:
            lease_stack = leases.pop_all()
        try:
            if broker is not None:
                attached = self._try_attach_broker(
                    broker,
                    pool_key=pool_key,
                    sig_hash=sig_hash,
                    target_id=target_id,
                    installation=primary_install,
                    installations=installations,
                    argv=argv,
                    lease_stack=lease_stack,
                )
                if attached is not None:
                    return attached

                transport = JsonlProcess.open_broker(
                    broker,
                    process_key=pool_key,
                    argv=list(argv),
                    cwd=spawn_cwd,
                    env=env,
                    signature=sig_hash,
                    metadata={
                        "harness_id": "acp_agent",
                        "acp_shared": True,
                        "acp_ready": False,
                        "installation": primary_install,
                        "acp_target_id": target_id,
                        "installations": list(installations),
                        "installation_lock_paths": lock_paths,
                        "shared_sessions": [],
                    },
                    cancel_source=cancel_source,
                )
            else:
                transport = JsonlProcess(
                    list(argv),
                    cwd=spawn_cwd,
                    env=env,
                    cancel_source=cancel_source,
                )

            try:
                init_info, init_rpc_ids, init_seq = _initialize_transport(
                    transport,
                    client_capabilities=client_capabilities,
                )
                protocol_version = int(init_info.get("protocol_version") or ACP_PROTOCOL_V1)
                capabilities = dict(init_info.get("capabilities") or {})
                steering = bool(init_info.get("steering_supported", False))
                tool_cancel = bool(init_info.get("tool_call_cancel_supported", protocol_version >= 2))
                tool_cancel_reason = bool(init_info.get("tool_call_cancel_reason_supported", False))
                prompt_caps = dict(init_info.get("prompt_capabilities") or {})
                if transport.is_broker_backed:
                    transport.commit_broker_rpc(
                        init_rpc_ids,
                        metadata_patch={
                            "acp_ready": True,
                            "acp_shared": True,
                            "acp_target_id": target_id,
                            "acp_protocol_version": protocol_version,
                            "acp_capabilities": capabilities,
                            "acp_steering_supported": steering,
                            "acp_tool_call_cancel_supported": tool_cancel,
                            "acp_tool_call_cancel_reason_supported": tool_cancel_reason,
                            "acp_prompt_capabilities": prompt_caps,
                        },
                    )
                transport.set_cancel_source(None)
                return AcpSharedProcess(
                    pool_key=pool_key,
                    target_id=target_id,
                    installation=primary_install,
                    installations=installations,
                    argv=tuple(argv),
                    signature_hash=sig_hash,
                    transport=transport,
                    capabilities=capabilities,
                    steering_supported=steering,
                    tool_call_cancel_supported=tool_cancel,
                    tool_call_cancel_reason_supported=tool_cancel_reason,
                    prompt_capabilities=prompt_caps,
                    protocol_version=protocol_version,
                    initial_sequence=init_seq,
                    lease_stack=lease_stack,
                    on_dead=self._on_process_dead,
                )
            except BaseException:
                transport.close()
                raise
        except BaseException:
            try:
                lease_stack.close()
            except Exception:
                pass
            raise

    def _try_attach_broker(
        self,
        broker,
        *,
        pool_key: str,
        sig_hash: str,
        target_id: str,
        installation: str,
        installations: tuple[str, ...],
        argv: list[str],
        lease_stack: ExitStack,
    ) -> AcpSharedProcess | None:
        existing = broker.inspect(process_key=pool_key)
        if existing is None:
            return None
        proc_id = str(existing["process_id"])
        meta = existing.get("metadata") or {}
        compatible = (
            bool(existing.get("alive"))
            and str(existing.get("signature") or "") == sig_hash
            and meta.get("acp_shared") is True
            and meta.get("acp_ready") is True
            and meta.get("acp_target_id") == target_id
        )
        if not compatible:
            observed_gen = int(existing.get("writer_generation") or 1)
            closed = broker.close_process(
                process_id=proc_id,
                writer_generation=observed_gen,
                force_admin=True,
                require_idle=True,
                require_unattached=True,
            )
            if not closed and existing.get("alive"):
                raise BrokerConflictError(
                    f"Refusing to replace incompatible live shared Broker ACP process {proc_id}."
                )
            return None

        observed_gen = int(existing.get("writer_generation") or 1)
        claim_id = uuid.uuid4().hex
        claimed = broker.claim_writer(
            process_id=proc_id,
            expected_generation=observed_gen,
            claim_id=claim_id,
        )
        writer_gen = int(claimed["writer_generation"])
        claimed_meta = claimed.get("metadata") or {}
        raw_inflight = claimed.get("rpc_inflight")
        inflight_map = dict(raw_inflight) if isinstance(raw_inflight, dict) else {}
        max_inflight_id = max((int(k) for k in inflight_map), default=0)
        initial_sequence = max(int(claimed.get("rpc_sequence") or 0), max_inflight_id)
        after_seq = int(claimed.get("rpc_acked_seq") or 0)

        try:
            transport = JsonlProcess.attach_broker(
                broker,
                process_id=proc_id,
                after_seq=after_seq,
                claim_writer=False,
                writer_generation=writer_gen,
            )
        except BrokerBufferGapError as exc:
            print(
                f"[acp-mux] retiring desynchronized shared broker process {proc_id} after buffer gap: {exc}",
                file=sys.stderr,
            )
            broker.close_process(process_id=proc_id, writer_generation=writer_gen, force_admin=False)
            return None

        try:
            if inflight_map:
                completed_ids = _settle_shared_broker_inflight(
                    transport,
                    inflight=inflight_map,
                    active_sessions=list(claimed_meta.get("shared_sessions") or []),
                )
                if completed_ids:
                    transport.commit_broker_rpc(completed_ids)
                else:
                    transport.ack_broker_seq()
            elif transport.applied_seq > after_seq:
                transport.ack_broker_seq()
            if not transport.is_alive():
                transport.close()
                return None
            protocol_version = int(claimed_meta.get("acp_protocol_version") or ACP_PROTOCOL_V1)
            capabilities = dict(claimed_meta.get("acp_capabilities") or {})
            steering = bool(claimed_meta.get("acp_steering_supported", False))
            tool_cancel = bool(claimed_meta.get("acp_tool_call_cancel_supported", protocol_version >= 2))
            tool_cancel_reason = bool(claimed_meta.get("acp_tool_call_cancel_reason_supported", False))
            prompt_caps = dict(claimed_meta.get("acp_prompt_capabilities") or {})
            return AcpSharedProcess(
                pool_key=pool_key,
                target_id=target_id,
                installation=installation,
                installations=installations,
                argv=tuple(argv),
                signature_hash=sig_hash,
                transport=transport,
                capabilities=capabilities,
                steering_supported=steering,
                tool_call_cancel_supported=tool_cancel,
                tool_call_cancel_reason_supported=tool_cancel_reason,
                prompt_capabilities=prompt_caps,
                protocol_version=protocol_version,
                initial_sequence=initial_sequence,
                lease_stack=lease_stack,
                on_dead=self._on_process_dead,
            )
        except BaseException:
            transport.detach()
            raise

    def snapshot_processes(self, harness_id: str | None = None) -> list[AcpSharedProcess]:
        with self._lock:
            items = list(self._processes.values())
        result: list[AcpSharedProcess] = []
        for proc in items:
            if not proc.is_alive():
                self._on_process_dead(proc)
                continue
            if harness_id is not None and proc.installation != harness_id:
                continue
            result.append(proc)
        return result

    def close_by_process_id(self, process_id: str) -> bool:
        target = str(process_id or "").strip()
        if not target:
            return False
        matched: AcpSharedProcess | None = None
        with self._lock:
            for key, proc in list(self._processes.items()):
                if proc.broker_process_id == target or proc.pool_key == target:
                    matched = self._processes.pop(key, None)
                    break
        if matched is None:
            return False
        matched.close()
        return True

    def close_installation(self, installation: str) -> int:
        with self._lock:
            targets = [
                self._processes.pop(key)
                for key, proc in list(self._processes.items())
                if installation in proc.installations or proc.installation == installation
            ]
        for proc in targets:
            proc.close()
        return len(targets)

    def close_idle(self, harness_id: str | None = None) -> int:
        closed = 0
        for proc in self.snapshot_processes(harness_id):
            if proc.has_running_session():
                continue
            with self._lock:
                if self._processes.get(proc.pool_key) is proc:
                    self._processes.pop(proc.pool_key, None)
            proc.close()
            closed += 1
        return closed

    def detach_all(self, harness_id: str | None = None) -> None:
        with self._lock:
            targets = [
                self._processes.pop(key)
                for key, proc in list(self._processes.items())
                if harness_id is None or proc.installation == harness_id
            ]
        for proc in targets:
            proc.detach(ack_cursor=True)

    def close_all(self, harness_id: str | None = None) -> None:
        with self._lock:
            targets = [
                self._processes.pop(key)
                for key, proc in list(self._processes.items())
                if harness_id is None or proc.installation == harness_id
            ]
        for proc in targets:
            proc.close()
