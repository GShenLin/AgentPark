"""Standalone local Process Broker daemon that owns child process trees across server restarts."""
from __future__ import annotations

import argparse
import json
import os
import secrets
import signal
import socketserver
import sys
import threading
import time
from typing import Any
import uuid

from src.file_transaction import LockBusyError, atomic_write_text, interprocess_file_lock
from .handler import BrokerRequestHandler
from .managed_child import ManagedChild
from .protocol import (
    BROKER_PROTOCOL_VERSION,
    BrokerEndpoint,
    broker_lock_path,
    broker_state_path,
)

EXITED_RETENTION_SECONDS = 300.0
DEFAULT_IDLE_ATTACHED_TTL_SECONDS = 900.0
DEFAULT_IDLE_UNATTACHED_TTL_SECONDS = 180.0
DEFAULT_IDLE_REAPER_INTERVAL_SECONDS = 30.0


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


class ProcessBrokerServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        workspace_root: str,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        idle_attached_ttl: float | None = None,
        idle_unattached_ttl: float | None = None,
        reaper_interval: float | None = None,
    ) -> None:
        self.workspace_root = os.path.abspath(workspace_root)
        self.token = secrets.token_hex(32)
        self.started_at = time.time()
        self.registry_lock = threading.RLock()
        self.lifecycle_cond = threading.Condition(self.registry_lock)
        self.children: dict[str, ManagedChild] = {}
        self.by_key: dict[str, str] = {}
        self.reserving_keys: set[str] = set()
        self.active_spawns = 0
        self.active_closes = 0
        self.draining = False
        self.shutdown_event = threading.Event()
        self.idle_attached_ttl = (
            _env_float("AGENTPARK_BROKER_IDLE_TTL_SECONDS", DEFAULT_IDLE_ATTACHED_TTL_SECONDS)
            if idle_attached_ttl is None else float(idle_attached_ttl)
        )
        self.idle_unattached_ttl = (
            _env_float("AGENTPARK_BROKER_UNATTACHED_IDLE_TTL_SECONDS", DEFAULT_IDLE_UNATTACHED_TTL_SECONDS)
            if idle_unattached_ttl is None else float(idle_unattached_ttl)
        )
        self.reaper_interval = (
            _env_float("AGENTPARK_BROKER_REAPER_INTERVAL_SECONDS", DEFAULT_IDLE_REAPER_INTERVAL_SECONDS)
            if reaper_interval is None else float(reaper_interval)
        )
        super().__init__((host, port), BrokerRequestHandler)
        self._reaper_thread: threading.Thread | None = None
        if self.reaper_interval > 0:
            self._reaper_thread = threading.Thread(
                target=self._idle_reaper_loop,
                name="process-broker-reaper",
                daemon=True,
            )
            self._reaper_thread.start()

    @property
    def endpoint(self) -> BrokerEndpoint:
        host, port = self.server_address
        return BrokerEndpoint(
            protocol_version=BROKER_PROTOCOL_VERSION,
            pid=os.getpid(),
            host=str(host),
            port=int(port),
            token=self.token,
            workspace_root=self.workspace_root,
            started_at=self.started_at,
        )

    def _reap_expired_exited(self) -> None:
        now = time.time()
        expired: list[ManagedChild] = []
        with self.registry_lock:
            for pid, child in list(self.children.items()):
                if child.exited and child.exited_at is not None and (now - child.exited_at) > EXITED_RETENTION_SECONDS:
                    if not child.subscribers and child.process_key not in self.reserving_keys:
                        self.children.pop(pid, None)
                        if child.process_key and self.by_key.get(child.process_key) == pid:
                            self.by_key.pop(child.process_key, None)
                        expired.append(child)
        for child in expired:
            try:
                child.close(graceful_timeout=0.1)
            except Exception as exc:
                print(f"[process-broker] failed reaping exited process {child.process_id}: {exc}", file=sys.stderr, flush=True)

    def _idle_reaper_loop(self) -> None:
        while not self.shutdown_event.wait(timeout=max(0.05, self.reaper_interval)):
            if self.draining:
                return
            try:
                self._reap_expired_exited()
                self.reap_idle_children()
            except Exception as exc:
                print(f"[process-broker] idle reaper error: {exc}", file=sys.stderr, flush=True)

    def reap_idle_children(
        self,
        *,
        now: float | None = None,
        attached_ttl: float | None = None,
        unattached_ttl: float | None = None,
        installation: str = "",
        graceful_timeout: float = 3.0,
    ) -> list[str]:
        """Close alive children that have exceeded their attached or unattached idle TTL."""
        ts = time.time() if now is None else float(now)
        eff_attached = self.idle_attached_ttl if attached_ttl is None else float(attached_ttl)
        eff_unattached = self.idle_unattached_ttl if unattached_ttl is None else float(unattached_ttl)
        target_install = str(installation or "").strip()
        victims: list[tuple[ManagedChild, str]] = []
        with self.registry_lock:
            if self.draining:
                return []
            for pid, child in list(self.children.items()):
                if target_install:
                    installs = child.metadata.get("installations")
                    direct = str(child.metadata.get("installation") or child.metadata.get("harness_id") or "").strip()
                    matches = (isinstance(installs, list) and target_install in installs) or direct == target_install
                    if not matches:
                        continue
                with child.lock:
                    if child.closing or child.disposed or child.exited or child.close_failed:
                        continue
                    if child.metadata.get("disable_idle_reap") is True:
                        continue
                    if child.rpc_inflight:
                        continue
                    live_subs = child._prune_dead_subscribers_locked()
                    idle_seconds = ts - float(child.last_used_at or child.created_at)
                threshold = eff_unattached if live_subs == 0 else eff_attached
                if threshold < 0 or idle_seconds < threshold:
                    continue
                if not child.try_begin_close(
                    force_admin=True,
                    require_idle=True,
                    require_unattached=(live_subs == 0),
                    close_reason="idle_reap",
                ):
                    continue
                self.children.pop(pid, None)
                reserved_key = ""
                if child.process_key:
                    if self.by_key.get(child.process_key) == pid:
                        self.by_key.pop(child.process_key, None)
                    reserved_key = child.process_key
                    self.reserving_keys.add(reserved_key)
                self.active_closes += 1
                victims.append((child, reserved_key))

        closed_ids: list[str] = []
        for child, reserved_key in victims:
            close_err: str | None = None
            try:
                child.finish_close(graceful_timeout=graceful_timeout)
                closed_ids.append(child.process_id)
            except Exception as exc:
                close_err = f"{type(exc).__name__}: {exc}"
                print(f"[process-broker] failed reaping idle process {child.process_id}: {exc}", file=sys.stderr, flush=True)
            finally:
                with self.registry_lock:
                    if close_err is not None and not child.disposed:
                        with child.lock:
                            child.closing = False
                            child.close_failed = True
                            child.close_error = close_err
                        self.children[child.process_id] = child
                        if child.process_key:
                            self.by_key[child.process_key] = child.process_id
                    if reserved_key:
                        self.reserving_keys.discard(reserved_key)
                    self.active_closes -= 1
                    self.lifecycle_cond.notify_all()
        return closed_ids

    def process_count(self) -> int:
        with self.registry_lock:
            return len(self.children)

    def list_processes(self) -> list[dict[str, Any]]:
        self._reap_expired_exited()
        with self.registry_lock:
            snapshot = list(self.children.values())
        return [child.summary() for child in snapshot]

    def get_child(self, *, process_id: str = "", process_key: str = "") -> ManagedChild | None:
        with self.registry_lock:
            if process_id:
                return self.children.get(process_id)
            if process_key:
                mapped = self.by_key.get(process_key)
                if mapped:
                    return self.children.get(mapped)
            return None

    def spawn(
        self,
        *,
        process_key: str,
        argv: list[str],
        cwd: str,
        env: dict[str, str] | None,
        signature: str,
        metadata: dict[str, Any],
    ) -> dict[str, Any]:
        stale: ManagedChild | None = None
        with self.registry_lock:
            if self.draining:
                raise RuntimeError("Process broker is shutting down; refusing new spawn.")
            if process_key:
                if process_key in self.reserving_keys:
                    raise FileExistsError(f"Lifecycle transition already in progress for key {process_key!r}")
                if process_key in self.by_key:
                    existing_id = self.by_key[process_key]
                    existing = self.children.get(existing_id)
                    if existing is not None and (existing.is_alive() or existing.close_failed):
                        raise FileExistsError(
                            f"Process still exists for key {process_key!r}: {existing_id} "
                            f"(close_failed={existing.close_failed})"
                        )
                    stale = self.children.pop(existing_id, None)
                    self.by_key.pop(process_key, None)
                self.reserving_keys.add(process_key)
            self.active_spawns += 1

        try:
            if stale is not None:
                stale.close(graceful_timeout=0.5)
            process_id = uuid.uuid4().hex
            child = ManagedChild(
                process_id=process_id,
                process_key=process_key,
                argv=argv,
                cwd=cwd,
                env=env,
                signature=signature,
                metadata=metadata,
            )
            with self.registry_lock:
                if self.draining:
                    child.close(graceful_timeout=0.5)
                    raise RuntimeError("Process broker began shutting down during spawn.")
                self.children[process_id] = child
                if process_key:
                    self.by_key[process_key] = process_id
            return child.summary()
        finally:
            with self.registry_lock:
                if process_key:
                    self.reserving_keys.discard(process_key)
                self.active_spawns -= 1
                self.lifecycle_cond.notify_all()

    def close_child(
        self,
        *,
        process_id: str = "",
        process_key: str = "",
        graceful_timeout: float = 3.0,
        writer_generation: int | None = None,
        force_admin: bool = False,
        require_idle: bool = False,
        require_unattached: bool = False,
    ) -> bool:
        child: ManagedChild | None = None
        reserved_key = ""
        with self.registry_lock:
            resolved_id = process_id or (self.by_key.get(process_key, "") if process_key else "")
            if not resolved_id:
                return False
            candidate = self.children.get(resolved_id)
            if candidate is None:
                return False
            if not candidate.try_begin_close(
                writer_generation=writer_generation,
                force_admin=force_admin,
                require_idle=require_idle,
                require_unattached=require_unattached,
                close_reason="closed",
            ):
                return False
            child = self.children.pop(resolved_id, None)
            if child is not None and child.process_key:
                if self.by_key.get(child.process_key) == resolved_id:
                    self.by_key.pop(child.process_key, None)
                reserved_key = child.process_key
                self.reserving_keys.add(reserved_key)
            self.active_closes += 1
        assert child is not None
        close_err: str | None = None
        try:
            child.finish_close(graceful_timeout=graceful_timeout)
            return True
        except BaseException as exc:
            close_err = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            with self.registry_lock:
                if close_err is not None and not child.disposed:
                    with child.lock:
                        child.closing = False
                        child.close_failed = True
                        child.close_error = close_err
                    self.children[child.process_id] = child
                    if child.process_key:
                        self.by_key[child.process_key] = child.process_id
                if reserved_key:
                    self.reserving_keys.discard(reserved_key)
                self.active_closes -= 1
                self.lifecycle_cond.notify_all()

    def close_matching_installation(self, installation: str, *, graceful_timeout: float = 3.0) -> list[str]:
        target = str(installation or "").strip()
        if not target:
            return []
        matched: list[tuple[ManagedChild, str]] = []
        with self.registry_lock:
            for pid, child in list(self.children.items()):
                installations = child.metadata.get("installations")
                if isinstance(installations, list) and target in installations:
                    if not child.try_begin_close(force_admin=True, close_reason="closed"):
                        continue
                    self.children.pop(pid, None)
                    reserved_key = ""
                    if child.process_key:
                        if self.by_key.get(child.process_key) == pid:
                            self.by_key.pop(child.process_key, None)
                        reserved_key = child.process_key
                        self.reserving_keys.add(reserved_key)
                    self.active_closes += 1
                    matched.append((child, reserved_key))
        closed_ids: list[str] = []
        errors: list[str] = []
        for child, reserved_key in matched:
            close_err: str | None = None
            try:
                child.finish_close(graceful_timeout=graceful_timeout)
                closed_ids.append(child.process_id)
            except Exception as exc:
                close_err = f"{type(exc).__name__}: {exc}"
                errors.append(f"{child.process_id}: {exc}")
            finally:
                with self.registry_lock:
                    if close_err is not None and not child.disposed:
                        with child.lock:
                            child.closing = False
                            child.close_failed = True
                            child.close_error = close_err
                        self.children[child.process_id] = child
                        if child.process_key:
                            self.by_key[child.process_key] = child.process_id
                    if reserved_key:
                        self.reserving_keys.discard(reserved_key)
                    self.active_closes -= 1
                    self.lifecycle_cond.notify_all()
        if errors:
            raise RuntimeError("Failed closing matching broker processes: " + "; ".join(errors))
        return closed_ids

    def drain_and_close_all_children(self) -> list[str]:
        self.shutdown_event.set()
        errors: list[str] = []
        with self.registry_lock:
            self.draining = True
            deadline = time.monotonic() + 15.0
            while self.active_spawns > 0 or self.active_closes > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    errors.append(
                        f"Timed out draining broker lifecycle ops (spawns={self.active_spawns}, closes={self.active_closes})."
                    )
                    break
                self.lifecycle_cond.wait(timeout=remaining)
            children = list(self.children.values())
        for child in children:
            try:
                child.finish_close(graceful_timeout=2.0, close_reason="broker_shutdown")
            except Exception as exc:
                err_text = f"{type(exc).__name__}: {exc}"
                errors.append(f"{child.process_id}: {exc}")
                with child.lock:
                    child.closing = False
                    child.close_failed = True
                    child.close_error = err_text
            else:
                with self.registry_lock:
                    self.children.pop(child.process_id, None)
                    if child.process_key and self.by_key.get(child.process_key) == child.process_id:
                        self.by_key.pop(child.process_key, None)
        return errors


def _remove_state_if_owned(state_path: str, expected_pid: int) -> None:
    if not os.path.isfile(state_path):
        return
    try:
        with open(state_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if int(data.get("pid", 0)) != expected_pid:
            return
        os.remove(state_path)
    except OSError:
        pass


def run_broker_daemon(workspace_root: str) -> int:
    root = os.path.abspath(workspace_root)
    runtime_dir = os.path.join(root, ".runtime")
    os.makedirs(runtime_dir, exist_ok=True)
    lock_path = broker_lock_path(root)
    state_path = broker_state_path(root)

    try:
        lock_ctx = interprocess_file_lock(lock_path, blocking=False)
    except Exception as exc:
        print(f"[process-broker] failed to initialize lock: {exc}", file=sys.stderr, flush=True)
        return 1

    try:
        with lock_ctx:
            server = ProcessBrokerServer(root)
            atomic_write_text(
                state_path,
                json.dumps(server.endpoint.to_dict(), ensure_ascii=False, indent=2) + "\n",
            )
            print(
                f"[process-broker] listening on {server.endpoint.host}:{server.endpoint.port} "
                f"pid={os.getpid()} workspace={root}",
                flush=True,
            )

            def _request_shutdown(*_args) -> None:
                server.shutdown_event.set()
                threading.Thread(target=server.shutdown, daemon=True).start()

            for sig_name in ("SIGTERM", "SIGINT"):
                sig = getattr(signal, sig_name, None)
                if sig is not None:
                    try:
                        signal.signal(sig, _request_shutdown)
                    except (OSError, ValueError):
                        pass

            try:
                server.serve_forever(poll_interval=0.25)
            finally:
                server.server_close()
                errors = server.drain_and_close_all_children()
                if errors:
                    print(f"[process-broker] shutdown errors: {'; '.join(errors)}", file=sys.stderr, flush=True)
                _remove_state_if_owned(state_path, os.getpid())
                print(f"[process-broker] stopped pid={os.getpid()}", flush=True)
    except LockBusyError:
        print(f"[process-broker] broker already running for {root}", flush=True)
        return 0
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AgentPark local Process Broker daemon")
    parser.add_argument("--workspace-root", required=True, help="Workspace root directory")
    args = parser.parse_args(argv)
    return run_broker_daemon(args.workspace_root)


if __name__ == "__main__":
    raise SystemExit(main())
