"""Owned resident JSONL transport; supports direct local and Process Broker ownership."""
from __future__ import annotations

from collections import deque
import json
import os
import queue
import subprocess
import threading
from typing import Any

from src.process_broker import BrokerBufferGapError, BrokerStaleWriterError, BrokerStreamDisconnectedError
from src.runtime_cancellation import raise_if_cancel_requested
from .contracts import HarnessDetachRequested
from .process import stop_process


class JsonlProcess:
    def __init__(
        self,
        argv=None,
        *,
        cwd=None,
        env=None,
        cancel_source=None,
        detach_source=None,
        _broker=None,
        _broker_process_id: str = "",
        _broker_after_seq: int = 0,
        _broker_writer_generation: int | None = None,
    ):
        self.job = None
        self.closed = threading.Event()
        self.disposed = False
        self.inbox = queue.Queue(maxsize=4096)
        self.errors = deque(maxlen=100)
        self.process = None
        self._broker = _broker
        self.broker_process_id = str(_broker_process_id or "")
        self.writer_generation = _broker_writer_generation
        self._subscription = None
        self._broker_eof = threading.Event()
        self._broker_child_exited = threading.Event()
        self.broker_close_reason: str = ""
        self._broker_superseded = threading.Event()
        self._broker_stream_lost = threading.Event()
        self.last_seq = int(_broker_after_seq or 0)
        self.popped_seq = int(_broker_after_seq or 0)
        self.applied_seq = int(_broker_after_seq or 0)
        self.broker_acked_seq = int(_broker_after_seq or 0)
        self.set_cancel_source(cancel_source)
        self.set_detach_source(detach_source)

        if self._broker is not None:
            if not self.broker_process_id:
                raise ValueError("Broker-backed JsonlProcess requires _broker_process_id.")
            self._subscription = self._broker.subscribe(
                process_id=self.broker_process_id,
                after_seq=self.last_seq,
                writer_generation=self.writer_generation,
            )
            if self._subscription.gap:
                gap = self._subscription.gap
                self._broker_stream_lost.set()
                self._broker_eof.set()
                self.closed.set()
                self.disposed = True
                try:
                    self._subscription.close()
                finally:
                    self._subscription = None
                raise BrokerBufferGapError(
                    "Broker stdout buffer gap detected before reattach "
                    f"(requested after_seq={gap.get('requested_after_seq')}, "
                    f"first_available={gap.get('first_available_seq')})."
                )
            self.workers = [
                threading.Thread(
                    target=self._read_broker,
                    name=f"jsonl-broker-{self.broker_process_id[:8]}",
                    daemon=True,
                )
            ]
            self.workers[0].start()
            return

        if argv is None or cwd is None:
            raise ValueError("Local JsonlProcess requires argv and cwd.")
        if os.name == "nt":
            from .windows_job import WindowsJob
            self.job = WindowsJob()
        try:
            self.process = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=-1,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                start_new_session=os.name != "nt",
            )
            if self.job:
                self.job.assign(int(self.process._handle))
        except BaseException:
            if self.process:
                stop_process(self.process)
            if self.job:
                self.job.close()
            raise
        self.workers = [
            threading.Thread(target=self._read, daemon=True),
            threading.Thread(target=self._read_errors, daemon=True),
        ]
        for worker in self.workers:
            worker.start()

    @classmethod
    def open_broker(
        cls,
        broker,
        *,
        process_key: str,
        argv: list[str],
        cwd: str,
        env: dict[str, str] | None = None,
        signature: str = "",
        metadata: dict[str, Any] | None = None,
        cancel_source=None,
        detach_source=None,
        **kwargs,
    ):
        summary = broker.spawn(
            process_key=process_key,
            argv=argv,
            cwd=cwd,
            env=env,
            signature=signature,
            metadata=metadata,
        )
        process_id = str(summary["process_id"])
        writer_gen = int(summary.get("writer_generation", 1))
        try:
            return cls(
                cancel_source=cancel_source,
                detach_source=detach_source,
                _broker=broker,
                _broker_process_id=process_id,
                _broker_after_seq=0,
                _broker_writer_generation=writer_gen,
                **kwargs,
            )
        except BaseException:
            try:
                broker.close_process(process_id=process_id, writer_generation=writer_gen)
            except Exception:
                pass
            raise

    @classmethod
    def attach_broker(
        cls,
        broker,
        *,
        process_id: str,
        after_seq: int = 0,
        cancel_source=None,
        detach_source=None,
        claim_writer: bool = True,
        writer_generation: int | None = None,
        **kwargs,
    ):
        resolved_gen = writer_generation
        if claim_writer:
            claimed = broker.claim_writer(process_id=process_id)
            resolved_gen = int(claimed.get("writer_generation", 1))
        elif resolved_gen is None:
            raise ValueError("attach_broker(claim_writer=False) requires explicit writer_generation.")
        return cls(
            cancel_source=cancel_source,
            detach_source=detach_source,
            _broker=broker,
            _broker_process_id=process_id,
            _broker_after_seq=after_seq,
            _broker_writer_generation=int(resolved_gen),
            **kwargs,
        )

    @property
    def is_broker_backed(self) -> bool:
        return self._broker is not None and bool(self.broker_process_id)

    @property
    def broker_superseded(self) -> bool:
        return self._broker_superseded.is_set()

    @property
    def broker_stream_lost(self) -> bool:
        return self._broker_stream_lost.is_set()

    @property
    def broker_child_exited(self) -> bool:
        return self._broker_child_exited.is_set()

    @property
    def expected_broker_exit(self) -> bool:
        return self.broker_close_reason in {"idle_reap", "closed", "broker_shutdown"}

    @property
    def consumed_seq(self) -> int:
        return self.applied_seq

    def commit_applied_seq(self) -> None:
        if self.popped_seq > self.applied_seq:
            self.applied_seq = self.popped_seq

    def set_broker_metadata(self, metadata: dict[str, Any], *, merge: bool = True) -> dict[str, Any] | None:
        if not self.is_broker_backed:
            return None
        assert self.writer_generation is not None
        try:
            return self._broker.set_metadata(
                process_id=self.broker_process_id,
                metadata=metadata,
                merge=merge,
                writer_generation=self.writer_generation,
            )
        except BrokerStaleWriterError:
            self._broker_superseded.set()
            raise

    def send_broker_rpc(self, request_id: int, method: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        self._raise_if_detach_requested()
        raise_if_cancel_requested(self.cancel_source)
        encoded_line = json.dumps(payload, ensure_ascii=False) + "\n"
        if not self.is_broker_backed:
            self.process.stdin.write(encoded_line.encode("utf-8"))
            self.process.stdin.flush()
            return None
        assert self.writer_generation is not None
        try:
            return self._broker.send_rpc(
                process_id=self.broker_process_id,
                request_id=request_id,
                method=method,
                data=encoded_line,
                writer_generation=self.writer_generation,
            )
        except BrokerStaleWriterError:
            self._broker_superseded.set()
            raise

    def commit_broker_rpc(
        self,
        completed_ids: list[int],
        *,
        state_version: int | None = None,
        state_snapshot_id: str | None = None,
        metadata_patch: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if not self.is_broker_backed:
            return None
        assert self.writer_generation is not None
        try:
            summary = self._broker.commit_rpc(
                process_id=self.broker_process_id,
                completed_ids=completed_ids,
                applied_seq=self.applied_seq,
                state_version=state_version,
                state_snapshot_id=state_snapshot_id,
                metadata_patch=metadata_patch,
                writer_generation=self.writer_generation,
            )
            raw_acked = summary.get("rpc_acked_seq") if isinstance(summary, dict) else None
            acked = raw_acked if type(raw_acked) is int else self.applied_seq
            if acked > self.broker_acked_seq:
                self.broker_acked_seq = acked
            return summary
        except BrokerStaleWriterError:
            self._broker_superseded.set()
            raise

    def complete_broker_rpc(self, request_id: int) -> dict[str, Any] | None:
        return self.commit_broker_rpc([request_id])

    def ack_broker_seq(
        self,
        *,
        state_version: int | None = None,
        state_snapshot_id: str | None = None,
        metadata_patch: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if not self.is_broker_backed:
            return None
        assert self.writer_generation is not None
        try:
            summary = self._broker.ack_seq(
                process_id=self.broker_process_id,
                applied_seq=self.applied_seq,
                state_version=state_version,
                state_snapshot_id=state_snapshot_id,
                metadata_patch=metadata_patch,
                writer_generation=self.writer_generation,
            )
            raw_acked = summary.get("rpc_acked_seq") if isinstance(summary, dict) else None
            acked = raw_acked if type(raw_acked) is int else self.applied_seq
            if acked > self.broker_acked_seq:
                self.broker_acked_seq = acked
            return summary
        except BrokerStaleWriterError:
            self._broker_superseded.set()
            raise

    def set_cancel_source(self, cancel_source):
        self.cancel_source = cancel_source

    def set_detach_source(self, detach_source):
        self.detach_source = detach_source

    def _raise_if_detach_requested(self) -> None:
        source = self.detach_source
        if source is None:
            return
        is_set = getattr(source, "is_set", None)
        if callable(is_set) and is_set():
            raise HarnessDetachRequested("Control-plane detach requested.")

    def is_alive(self):
        if self.closed.is_set() or self.disposed:
            return False
        if self._broker is not None:
            return not self._broker_eof.is_set()
        return self.process is not None and self.process.poll() is None

    def _put(self, value):
        while not self.closed.is_set():
            try:
                self.inbox.put(value, timeout=0.1)
                return
            except queue.Full:
                continue

    def _read_broker(self):
        assert self._subscription is not None
        try:
            if self._subscription.gap:
                gap = self._subscription.gap
                self._broker_stream_lost.set()
                self._put(
                    BrokerBufferGapError(
                        "Broker stdout buffer gap detected before reattach "
                        f"(requested after_seq={gap.get('requested_after_seq')}, "
                        f"first_available={gap.get('first_available_seq')})."
                    )
                )
                return
            expected_seq = self.last_seq + 1
            while not self.closed.is_set():
                event = self._subscription.next_event()
                if event is None:
                    if not self.closed.is_set():
                        self._broker_stream_lost.set()
                        self._put(BrokerStreamDisconnectedError("Broker stdout subscription disconnected unexpectedly."))
                    return
                kind = event.get("event")
                if kind == "stdout":
                    seq = int(event.get("seq") or 0)
                    if seq != expected_seq:
                        self._broker_stream_lost.set()
                        raise BrokerStreamDisconnectedError(
                            f"Broker stdout sequence discontinuity (expected {expected_seq}, got {seq})."
                        )
                    expected_seq = seq + 1
                    self.last_seq = seq
                    line = event.get("line")
                    if not isinstance(line, str):
                        raise ValueError("Broker stdout event must contain a string line.")
                    value = json.loads(line)
                    if not isinstance(value, dict):
                        raise ValueError("Harness JSONL frame must be an object.")
                    self._put(("__broker_seq__", seq, value))
                elif kind == "eof":
                    self.broker_close_reason = str(event.get("close_reason") or "").strip()
                    self._broker_child_exited.set()
                    stderr_tail = str(event.get("stderr") or "")
                    if stderr_tail:
                        self.errors.append(stderr_tail)
                    err = str(event.get("error") or "")
                    if err:
                        self._put(RuntimeError(err))
                    return
                elif kind == "error":
                    msg = str(event.get("error") or "Broker stream error.")
                    if "superseded" in msg.lower():
                        self._broker_superseded.set()
                        self._put(BrokerStaleWriterError(msg))
                    else:
                        self._broker_stream_lost.set()
                        self._put(BrokerStreamDisconnectedError(msg))
                    return
        except BrokerStreamDisconnectedError as exc:
            if not self.closed.is_set():
                self._broker_stream_lost.set()
                self._put(exc)
        except OSError as exc:
            if not self.closed.is_set():
                self._broker_stream_lost.set()
                self._put(BrokerStreamDisconnectedError(f"Broker subscription transport failed: {exc}"))
        except Exception as exc:
            if not self.closed.is_set():
                self._put(exc)
        finally:
            self._broker_eof.set()
            self._put(None)

    def _read(self):
        try:
            while raw_line := self.process.stdout.readline(16 * 1024 * 1024 + 1):
                if len(raw_line) > 16 * 1024 * 1024:
                    raise ValueError("Harness JSONL frame exceeds 16 MiB.")
                line = raw_line.decode("utf-8", errors="strict") if isinstance(raw_line, (bytes, bytearray)) else raw_line
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError("Harness JSONL frame must be an object.")
                self._put(value)
        except Exception as exc:
            self._put(exc)
        finally:
            self._put(None)

    def _read_errors(self):
        try:
            while raw_line := self.process.stderr.readline(8192):
                line = (
                    raw_line.decode("utf-8", errors="replace")
                    if isinstance(raw_line, (bytes, bytearray))
                    else str(raw_line)
                )
                self.errors.append(line)
        except Exception as exc:
            if not self.closed.is_set():
                self._put(exc)

    def send(self, value):
        self._raise_if_detach_requested()
        raise_if_cancel_requested(self.cancel_source)
        encoded_line = json.dumps(value, ensure_ascii=False) + "\n"
        if self._broker is not None:
            assert self.writer_generation is not None
            try:
                self._broker.write(
                    encoded_line,
                    process_id=self.broker_process_id,
                    writer_generation=self.writer_generation,
                )
            except BrokerStaleWriterError:
                self._broker_superseded.set()
                raise
            return
        self.process.stdin.write(encoded_line.encode("utf-8"))
        self.process.stdin.flush()

    def _unwrap_inbox_item(self, item):
        if isinstance(item, tuple) and len(item) == 3 and item[0] == "__broker_seq__":
            seq = int(item[1])
            if seq > self.popped_seq:
                self.popped_seq = seq
            return item[2]
        return item

    def pop_inbox(self, *, timeout: float | None = None, nowait: bool = False):
        if nowait:
            return self._unwrap_inbox_item(self.inbox.get_nowait())
        return self._unwrap_inbox_item(self.inbox.get(timeout=timeout))

    def receive(self, *, on_poll=None, auto_commit: bool = True):
        while True:
            self._raise_if_detach_requested()
            raise_if_cancel_requested(self.cancel_source)
            if on_poll is not None:
                on_poll()
            try:
                value = self.pop_inbox(timeout=0.1)
            except queue.Empty:
                if self.closed.is_set():
                    raise RuntimeError("Harness process was closed.")
                continue
            if value is None:
                raise RuntimeError("Harness exited before completing the request. " + "".join(self.errors)[-12000:])
            if isinstance(value, Exception):
                raise value
            if auto_commit:
                self.commit_applied_seq()
            return value

    def detach(self):
        """Disconnect from the Process Broker while keeping the remote child process alive."""
        if not self.is_broker_backed:
            self.close()
            return
        if self.disposed:
            return
        self.closed.set()
        if self._subscription is not None:
            self._subscription.close()
            self._subscription = None
        for worker in self.workers:
            worker.join(timeout=2)
        self.disposed = True

    def close(self):
        if self.disposed:
            return
        self.closed.set()
        if self._broker is not None:
            try:
                if self._subscription is not None:
                    self._subscription.close()
                    self._subscription = None
            finally:
                try:
                    self._broker.close_process(
                        process_id=self.broker_process_id,
                        writer_generation=self.writer_generation,
                        force_admin=False,
                    )
                except BrokerStaleWriterError:
                    # Outdated writer must never terminate a process claimed by a newer control plane.
                    pass
                finally:
                    for worker in self.workers:
                        worker.join(timeout=2)
                    self.disposed = True
            return

        try:
            self.process.stdin.close()
        finally:
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                stop_process(self.process)
            finally:
                if self.job:
                    self.job.close()
        for worker in self.workers:
            worker.join(timeout=2)
            if worker.is_alive():
                raise RuntimeError("Harness pipe reader did not stop after closing its process tree.")
        self.process.stdout.close()
        self.process.stderr.close()
        self.disposed = True
