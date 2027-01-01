"""Child process wrapper owned by the Process Broker daemon."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import select
import socket
import subprocess
import threading
import time
from typing import Any

from .os_child import spawn_owned_process, terminate_owned_process
from .protocol import MAX_LINE_BYTES, RESERVED_PROTOCOL_METADATA_KEYS
from .stdout_buffer import MAX_BUFFER_BYTES, MAX_BUFFER_EVENTS, StdoutRingBuffer

SUBSCRIBER_BATCH_LIMIT = 256
MAX_STDIN_QUEUE = 256
STDIN_ENQUEUE_TIMEOUT = 5.0
STDERR_TAIL_LINES = 200
STDERR_PREVIEW_CHARS = 12000


def peer_disconnected(sock: socket.socket) -> bool:
    try:
        readable, _, _ = select.select([sock], [], [], 0.0)
        if not readable:
            return False
        return sock.recv(1, socket.MSG_PEEK) == b""
    except OSError:
        return True


@dataclass(eq=False)
class Subscriber:
    invalidated: threading.Event = field(default_factory=threading.Event)
    writer_generation: int | None = None
    sock: socket.socket | None = None


class ManagedChild:
    """Own one child process, its OS Job/process-group, installation leases, and atomic RPC I/O."""

    def __init__(
        self,
        *,
        process_id: str,
        process_key: str,
        argv: list[str],
        cwd: str,
        env: dict[str, str] | None,
        signature: str,
        metadata: dict[str, Any],
    ) -> None:
        self.process_id = process_id
        self.process_key = process_key
        self.argv = list(argv)
        self.cwd = cwd
        self.signature = signature
        clean_meta = {k: v for k, v in metadata.items() if k not in RESERVED_PROTOCOL_METADATA_KEYS}
        self.metadata: dict[str, Any] = dict(clean_meta)
        self.created_at = time.time()
        self.last_used_at = self.created_at

        # First-class monotonic protocol fields (never directly overwritten by generic metadata).
        self.writer_generation = 1
        self.last_claim_id = ""
        self.seen_claim_ids: dict[str, tuple[int, int]] = {}
        self.rpc_sequence = 0
        self.rpc_inflight: dict[str, str] = {}
        self.rpc_acked_seq = 0
        self.state_version = 0
        self.state_snapshot_id = ""

        self.lock = threading.RLock()
        self._stdin_cond = threading.Condition(self.lock)
        self._event_cond = threading.Condition(self.lock)
        self._stdin_deque: deque[bytes | None] = deque()
        self._stdin_closed = False
        self._stdin_error: str = ""

        self.stdout_buffer = StdoutRingBuffer(max_events=MAX_BUFFER_EVENTS, max_bytes=MAX_BUFFER_BYTES)
        self.stderr_tail: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
        self.subscribers: set[Subscriber] = set()
        self.exited = False
        self.exit_code: int | None = None
        self.exited_at: float | None = None
        self.stdout_error: str = ""
        self.closing = False
        self.close_reason: str = ""
        self.close_failed = False
        self.close_error: str = ""
        self.disposed = False

        self.process, self.job, self._leases = spawn_owned_process(
            argv=self.argv,
            cwd=cwd,
            env=env,
            installation_lock_paths=self.metadata.get("installation_lock_paths"),
        )

        self._stdin_worker = threading.Thread(target=self._write_stdin, name=f"broker-in-{process_id[:8]}", daemon=True)
        self.workers = [
            threading.Thread(target=self._read_stdout, name=f"broker-out-{process_id[:8]}", daemon=True),
            threading.Thread(target=self._read_stderr, name=f"broker-err-{process_id[:8]}", daemon=True),
            self._stdin_worker,
        ]
        for worker in self.workers:
            worker.start()

    def is_alive(self) -> bool:
        with self.lock:
            if self.closing or self.close_failed or self.disposed or self.exited:
                return False
        assert self.process is not None
        return self.process.poll() is None

    def _require_writer_locked(self, writer_generation: int | None) -> None:
        if writer_generation is None or int(writer_generation) != self.writer_generation:
            raise PermissionError(
                f"Stale or missing writer generation {writer_generation!r} for {self.process_id} "
                f"(current {self.writer_generation})."
            )

    def _require_writable_locked(self) -> None:
        if self.closing or self.close_failed or self.disposed or self.exited:
            raise RuntimeError(f"Managed process {self.process_id} is no longer running (close_failed={self.close_failed}).")

    @property
    def last_seq(self) -> int:
        return self.stdout_buffer.last_seq

    @property
    def min_seq(self) -> int:
        return self.stdout_buffer.min_seq

    @property
    def evicted_any(self) -> bool:
        return self.stdout_buffer.evicted_any

    def _prune_dead_subscribers_locked(self) -> int:
        dead: list[Subscriber] = []
        for sub in self.subscribers:
            if sub.invalidated.is_set():
                dead.append(sub)
            elif sub.sock is not None and peer_disconnected(sub.sock):
                sub.invalidated.set()
                dead.append(sub)
        for sub in dead:
            self.subscribers.discard(sub)
        return len(self.subscribers)

    def _summary_locked(self) -> dict[str, Any]:
        assert self.process is not None
        code = self.process.poll()
        if code is not None and self.exit_code is None:
            self.exit_code = int(code)
        alive = (not self.closing and not self.close_failed and not self.disposed and not self.exited and code is None)
        merged_meta = {
            **self.metadata,
            "acp_sequence": self.rpc_sequence,
            "acp_last_seq": self.rpc_acked_seq,
            "acp_inflight_requests": dict(self.rpc_inflight),
        }
        return {
            "process_id": self.process_id,
            "process_key": self.process_key,
            "pid": int(self.process.pid),
            "cwd": self.cwd,
            "signature": self.signature,
            "metadata": merged_meta,
            "writer_generation": self.writer_generation,
            "rpc_sequence": self.rpc_sequence,
            "rpc_acked_seq": self.rpc_acked_seq,
            "rpc_inflight": dict(self.rpc_inflight),
            "state_version": self.state_version,
            "state_snapshot_id": self.state_snapshot_id,
            "subscriber_count": self._prune_dead_subscribers_locked(),
            "alive": alive,
            "close_reason": self.close_reason,
            "close_failed": self.close_failed,
            "close_error": self.close_error,
            "exited": self.exited or (code is not None),
            "exit_code": self.exit_code,
            "last_seq": self.last_seq,
            "min_seq": self.min_seq,
            "created_at": self.created_at,
            "last_used_at": self.last_used_at,
            "stdin_error": self._stdin_error,
            "stderr_tail": "".join(self.stderr_tail)[-STDERR_PREVIEW_CHARS:],
        }

    def summary(self) -> dict[str, Any]:
        with self.lock:
            return self._summary_locked()

    def claim_writer(
        self,
        *,
        expected_generation: int | None = None,
        claim_id: str = "",
    ) -> dict[str, Any]:
        clean_claim_id = str(claim_id or "").strip()
        with self.lock:
            self._require_writable_locked()
            # Lifetime claim_id idempotency: a previously used claim_id can NEVER trigger a second
            # generation increment; it succeeds idempotently ONLY while still the active claim with
            # the exact original expected_generation.
            if clean_claim_id and clean_claim_id in self.seen_claim_ids:
                orig_expected, orig_granted = self.seen_claim_ids[clean_claim_id]
                if (
                    clean_claim_id == self.last_claim_id
                    and orig_granted == self.writer_generation
                    and expected_generation is not None
                    and int(expected_generation) == orig_expected
                ):
                    self.last_used_at = time.time()
                    return self._summary_locked()
                raise PermissionError(
                    f"Reused claim_id {clean_claim_id!r} cannot be re-applied "
                    f"(expected={expected_generation!r}, original_expected={orig_expected}, "
                    f"original_granted={orig_granted}, current={self.writer_generation})."
                )
            if expected_generation is not None and int(expected_generation) != self.writer_generation:
                raise PermissionError(
                    f"Writer generation changed before claim ({expected_generation} != {self.writer_generation})."
                )
            old_gen = self.writer_generation
            self.writer_generation += 1
            self.last_claim_id = clean_claim_id
            if clean_claim_id:
                orig_exp = int(expected_generation) if expected_generation is not None else old_gen
                self.seen_claim_ids[clean_claim_id] = (orig_exp, self.writer_generation)
            self.last_used_at = time.time()
            # Invalidate subscribers bound to prior writer generations.
            for sub in list(self.subscribers):
                if sub.writer_generation is not None and sub.writer_generation <= old_gen:
                    sub.invalidated.set()
            self._event_cond.notify_all()
            return self._summary_locked()

    def update_metadata(
        self,
        patch: dict[str, Any],
        *,
        merge: bool = True,
        writer_generation: int | None = None,
    ) -> dict[str, Any]:
        forbidden = RESERVED_PROTOCOL_METADATA_KEYS.intersection(patch.keys())
        if forbidden:
            raise ValueError(f"Protocol metadata keys cannot be set directly: {sorted(forbidden)}")
        with self.lock:
            self._require_writable_locked()
            self._require_writer_locked(writer_generation)
            if merge:
                self.metadata.update(patch)
            else:
                self.metadata = dict(patch)
            self.last_used_at = time.time()
            return self._summary_locked()

    def _wait_stdin_space_locked(self, writer_generation: int | None) -> None:
        deadline = time.monotonic() + STDIN_ENQUEUE_TIMEOUT
        while len(self._stdin_deque) >= MAX_STDIN_QUEUE:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Managed process {self.process_id} stdin write queue is full.")
            self._stdin_cond.wait(timeout=remaining)
            self._require_writable_locked()
            self._require_writer_locked(writer_generation)
            if self._stdin_closed:
                raise RuntimeError(f"Managed process {self.process_id} closed while waiting to write.")
            if self._stdin_error:
                raise RuntimeError(f"Managed process stdin failed: {self._stdin_error}")

    def send_rpc(
        self,
        *,
        request_id: int,
        method: str,
        data: str,
        writer_generation: int | None,
    ) -> dict[str, Any]:
        """Atomically verify writer generation, reserve monotonic RPC id, and enqueue stdin bytes."""
        req_id = int(request_id)
        if req_id <= 0:
            raise ValueError("request_id must be a positive integer.")
        encoded = data.encode("utf-8")
        with self.lock:
            self._require_writable_locked()
            self._require_writer_locked(writer_generation)
            if self._stdin_closed:
                raise RuntimeError(f"Managed process {self.process_id} is no longer running.")
            if self._stdin_error:
                raise RuntimeError(f"Managed process stdin failed: {self._stdin_error}")
            if req_id <= self.rpc_sequence or str(req_id) in self.rpc_inflight:
                raise ValueError(
                    f"Non-monotonic or duplicate RPC request_id {req_id} (current sequence {self.rpc_sequence})."
                )
            self._wait_stdin_space_locked(writer_generation)
            if req_id <= self.rpc_sequence or str(req_id) in self.rpc_inflight:
                raise ValueError(f"Duplicate RPC request_id {req_id} after wait.")
            self.rpc_sequence = req_id
            self.rpc_inflight[str(req_id)] = str(method or "")
            self.last_used_at = time.time()
            self._stdin_deque.append(encoded)
            self._stdin_cond.notify_all()
            return self._summary_locked()

    def write(self, data: str, *, writer_generation: int | None) -> None:
        encoded = data.encode("utf-8")
        with self.lock:
            self._require_writable_locked()
            self._require_writer_locked(writer_generation)
            if self._stdin_closed:
                raise RuntimeError(f"Managed process {self.process_id} is no longer running.")
            if self._stdin_error:
                raise RuntimeError(f"Managed process stdin failed: {self._stdin_error}")
            self._wait_stdin_space_locked(writer_generation)
            self._stdin_deque.append(encoded)
            self._stdin_cond.notify_all()
            self.last_used_at = time.time()

    def _validate_applied_seq_locked(self, applied_seq: int) -> int:
        val = int(applied_seq)
        if val < self.rpc_acked_seq:
            raise ValueError(f"Refusing to regress rpc_acked_seq from {self.rpc_acked_seq} to {val}.")
        if val > self.last_seq:
            raise ValueError(f"Refusing to advance rpc_acked_seq to {val} past last_seq {self.last_seq}.")
        return val

    def _validate_state_commit_locked(
        self,
        state_version: int | None,
        state_snapshot_id: str | None,
    ) -> tuple[int | None, str | None]:
        if state_version is None and state_snapshot_id is None:
            return None, None
        if state_version is None or state_snapshot_id is None:
            raise ValueError("state_version and state_snapshot_id must be provided together.")
        ver = int(state_version)
        snap_id = str(state_snapshot_id).strip()
        if ver <= 0 or not snap_id:
            raise ValueError("state_version must be positive and state_snapshot_id must be non-empty.")
        if ver < self.state_version:
            raise ValueError(f"Refusing to regress state_version from {self.state_version} to {ver}.")
        if ver == self.state_version:
            if snap_id != self.state_snapshot_id:
                raise ValueError(
                    f"Conflicting state_snapshot_id {snap_id!r} for already committed state_version {ver} "
                    f"(expected {self.state_snapshot_id!r})."
                )
            return ver, snap_id
        expected_snap_id = f"s_{self.process_id[:12]}_{self.writer_generation}_{ver}"
        if snap_id != expected_snap_id:
            raise ValueError(
                f"state_snapshot_id {snap_id!r} does not match expected {expected_snap_id!r} "
                f"for process={self.process_id[:12]} gen={self.writer_generation} ver={ver}."
            )
        return ver, snap_id

    def commit_rpc(
        self,
        *,
        completed_ids: list[int],
        applied_seq: int | None = None,
        state_version: int | None = None,
        state_snapshot_id: str | None = None,
        metadata_patch: dict[str, Any] | None = None,
        writer_generation: int | None = None,
    ) -> dict[str, Any]:
        """Atomically validate and commit completed RPC IDs, applied stdout cursor, state version, and metadata."""
        if metadata_patch is not None:
            if not isinstance(metadata_patch, dict):
                raise ValueError("metadata_patch must be a JSON object.")
            forbidden = RESERVED_PROTOCOL_METADATA_KEYS.intersection(metadata_patch.keys())
            if forbidden:
                raise ValueError(f"Protocol metadata keys cannot be set directly: {sorted(forbidden)}")
        with self.lock:
            self._require_writable_locked()
            self._require_writer_locked(writer_generation)
            keys: list[str] = []
            seen: set[str] = set()
            for raw_id in completed_ids:
                key = str(int(raw_id))
                if key in seen:
                    continue
                if key not in self.rpc_inflight:
                    raise ValueError(f"RPC request_id {key} is not inflight on {self.process_id}.")
                seen.add(key)
                keys.append(key)
            validated_seq = self._validate_applied_seq_locked(applied_seq) if applied_seq is not None else None
            validated_version, validated_snapshot_id = self._validate_state_commit_locked(
                state_version, state_snapshot_id
            )
            for key in keys:
                self.rpc_inflight.pop(key, None)
            if validated_seq is not None:
                self.rpc_acked_seq = validated_seq
            if validated_version is not None and validated_snapshot_id is not None:
                self.state_version = validated_version
                self.state_snapshot_id = validated_snapshot_id
            if metadata_patch:
                self.metadata.update(metadata_patch)
            self.last_used_at = time.time()
            return self._summary_locked()

    def complete_rpc(
        self,
        *,
        request_id: int,
        applied_seq: int | None = None,
        writer_generation: int | None = None,
    ) -> dict[str, Any]:
        return self.commit_rpc(
            completed_ids=[int(request_id)],
            applied_seq=applied_seq,
            writer_generation=writer_generation,
        )

    def ack_seq(
        self,
        *,
        applied_seq: int,
        state_version: int | None = None,
        state_snapshot_id: str | None = None,
        metadata_patch: dict[str, Any] | None = None,
        writer_generation: int | None = None,
    ) -> dict[str, Any]:
        if metadata_patch is not None:
            if not isinstance(metadata_patch, dict):
                raise ValueError("metadata_patch must be a JSON object.")
            forbidden = RESERVED_PROTOCOL_METADATA_KEYS.intersection(metadata_patch.keys())
            if forbidden:
                raise ValueError(f"Protocol metadata keys cannot be set directly: {sorted(forbidden)}")
        with self.lock:
            self._require_writable_locked()
            self._require_writer_locked(writer_generation)
            validated_seq = self._validate_applied_seq_locked(applied_seq)
            validated_version, validated_snapshot_id = self._validate_state_commit_locked(
                state_version, state_snapshot_id
            )
            self.rpc_acked_seq = validated_seq
            if validated_version is not None and validated_snapshot_id is not None:
                self.state_version = validated_version
                self.state_snapshot_id = validated_snapshot_id
            if metadata_patch:
                self.metadata.update(metadata_patch)
            self.last_used_at = time.time()
            return self._summary_locked()

    def try_begin_close(
        self,
        *,
        writer_generation: int | None = None,
        force_admin: bool = False,
        require_idle: bool = False,
        require_unattached: bool = False,
        close_reason: str = "",
    ) -> bool:
        with self.lock:
            if self.closing or self.disposed:
                return False
            if self.close_failed and not force_admin:
                return False
            if not force_admin:
                self._require_writer_locked(writer_generation)
            elif writer_generation is not None and int(writer_generation) != self.writer_generation:
                return False
            still_running = (
                not self.close_failed
                and not self.exited
                and self.process is not None
                and self.process.poll() is None
            )
            if still_running:
                live_subs = self._prune_dead_subscribers_locked()
                if require_unattached and live_subs > 0:
                    return False
                abandoned_startup = (
                    require_unattached
                    and live_subs == 0
                    and self.state_version == 0
                    and self.metadata.get("harness_id") == "acp_agent"
                    and self.metadata.get("acp_ready") is False
                )
                if require_idle and not abandoned_startup:
                    if self.rpc_inflight:
                        return False
                    if self.metadata.get("harness_id") == "acp_agent" and self.metadata.get("acp_ready") is not True:
                        return False
            self.closing = True
            if close_reason and not self.close_reason:
                self.close_reason = str(close_reason)
            self._stdin_closed = True
            self._stdin_deque.append(None)
            self._stdin_cond.notify_all()
            return True

    def _write_stdin(self) -> None:
        assert self.process is not None and self.process.stdin is not None
        try:
            while True:
                with self.lock:
                    while not self._stdin_deque:
                        if self._stdin_closed:
                            return
                        self._stdin_cond.wait()
                    payload = self._stdin_deque.popleft()
                    self._stdin_cond.notify_all()
                if payload is None:
                    return
                self.process.stdin.write(payload)
                self.process.stdin.flush()
        except Exception as exc:
            err = f"Managed process stdin write failed: {type(exc).__name__}: {exc}"
            with self.lock:
                self._stdin_error = err
                self._event_cond.notify_all()
        finally:
            try:
                if not self.process.stdin.closed:
                    self.process.stdin.close()
            except OSError:
                pass

    def _eof_event_locked(self) -> dict[str, Any]:
        return {
            "event": "eof",
            "exit_code": self.exit_code,
            "close_reason": self.close_reason,
            "error": self.stdout_error or self._stdin_error,
            "stderr": "".join(self.stderr_tail)[-STDERR_PREVIEW_CHARS:],
        }

    def attach_subscriber(
        self,
        after_seq: int,
        *,
        writer_generation: int | None = None,
        sock: socket.socket | None = None,
    ) -> tuple[Subscriber | None, dict[str, Any] | None, dict[str, Any]]:
        with self.lock:
            if self.close_failed:
                raise RuntimeError(f"Managed process {self.process_id} is in close_failed state and cannot be attached.")
            if writer_generation is not None:
                self._require_writer_locked(writer_generation)
            gap = self.stdout_buffer.gap_for(after_seq)
            snap = self._summary_locked()
            if gap is not None or self.exited:
                return None, gap, snap
            sub = Subscriber(writer_generation=writer_generation, sock=sock)
            self.subscribers.add(sub)
            return sub, None, snap

    def read_subscriber_batch(
        self,
        sub: Subscriber | None,
        after_seq: int,
        *,
        max_events: int = SUBSCRIBER_BATCH_LIMIT,
        timeout: float = 0.1,
    ) -> tuple[list[tuple[int, str]], dict[str, Any] | None]:
        with self.lock:
            for waited in (False, True):
                if sub is not None and sub.invalidated.is_set():
                    return [], {"event": "error", "error": "Subscriber superseded by newer writer."}
                gap = self.stdout_buffer.gap_for(after_seq)
                if gap is not None:
                    return [], {
                        "event": "error",
                        "error": (
                            "Broker subscriber fell behind stdout ring buffer "
                            f"(requested after_seq={gap['requested_after_seq']}, "
                            f"first_available={gap['first_available_seq']})."
                        ),
                    }
                if self._stdin_error and not self.exited:
                    return [], {"event": "error", "error": self._stdin_error}
                batch = self.stdout_buffer.slice_after(after_seq, limit=max_events)
                if batch:
                    return batch, None
                if self.exited or sub is None:
                    return [], self._eof_event_locked()
                if waited:
                    return [], None
                self._event_cond.wait(timeout=timeout)
            return [], None

    def detach_subscriber(self, sub: Subscriber) -> None:
        with self.lock:
            self.subscribers.discard(sub)

    def _read_stdout(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        error_text = ""
        try:
            while raw_line := self.process.stdout.readline(MAX_LINE_BYTES + 1):
                if len(raw_line) > MAX_LINE_BYTES:
                    error_text = f"Child stdout line exceeds {MAX_LINE_BYTES} bytes."
                    break
                line = raw_line.decode("utf-8", errors="strict")
                line_bytes = len(raw_line)
                with self.lock:
                    self.stdout_buffer.append(line, encoded_bytes=line_bytes)
                    self._event_cond.notify_all()
        except Exception as exc:
            error_text = f"{type(exc).__name__}: {exc}"
        finally:
            code = self.process.poll()
            if code is None:
                try:
                    code = self.process.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    code = self.process.poll()
            with self.lock:
                self.exited = True
                self.exited_at = time.time()
                if code is not None:
                    self.exit_code = int(code)
                if error_text and not self.stdout_error:
                    self.stdout_error = error_text
                self._event_cond.notify_all()
                self.subscribers.clear()

    def _read_stderr(self) -> None:
        assert self.process is not None and self.process.stderr is not None
        try:
            while raw_line := self.process.stderr.readline(8192):
                line = raw_line.decode("utf-8", errors="replace")
                with self.lock:
                    self.stderr_tail.append(line)
        except Exception:
            pass

    def finish_close(self, *, graceful_timeout: float = 3.0, close_reason: str = "") -> None:
        """Complete process termination after try_begin_close() (or direct close)."""
        with self.lock:
            if self.disposed:
                return
            if close_reason and not self.close_reason:
                self.close_reason = str(close_reason)
            if not self.closing:
                self.closing = True
                self._stdin_closed = True
                self._stdin_deque.append(None)
                self._stdin_cond.notify_all()
        assert self.process is not None
        self._stdin_worker.join(timeout=0.5)
        terminate_owned_process(
            self.process,
            self.job,
            self._leases,
            stdin_worker_alive=self._stdin_worker.is_alive(),
            graceful_timeout=graceful_timeout,
        )
        for worker in self.workers:
            worker.join(timeout=2.0)
        for pipe in (self.process.stdout, self.process.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        with self.lock:
            self.exited = True
            self.exited_at = self.exited_at or time.time()
            code = self.process.poll()
            if code is not None:
                self.exit_code = int(code)
            self.close_failed = False
            self.close_error = ""
            self.disposed = True
            self._event_cond.notify_all()
            self.subscribers.clear()

    def close(self, *, graceful_timeout: float = 3.0) -> None:
        self.finish_close(graceful_timeout=graceful_timeout)
