from __future__ import annotations

from src.peer_network.coordinator_tls import coordinator_pin
from src.providers.curl_transport import CurlHttpTransport, CurlHttpError, CurlTransportError
import json
import logging
import platform
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from .identity import WorkerConfiguration, WorkerIdentity
from src.remote_workspace.operations import WorkspaceOperationRegistry
from .protocol import PROTOCOL_VERSION, ProtocolError, RemoteTask, decode_json_object, require_object


POLL_TIMEOUT_SECONDS = 20.0
CANCELLATION_POLL_TIMEOUT_SECONDS = 20.0
HEARTBEAT_INTERVAL_SECONDS = 10.0
RETRY_DELAY_SECONDS = 3.0
MAX_HTTP_RESPONSE_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_CONCURRENT_TASKS = 4
MAX_CONCURRENT_TASKS_LIMIT = 64


class RemoteHttpError(RuntimeError):
    def __init__(self, status_code: int | None, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code


class JsonHttpTransport:
    def post(self, url: str, payload: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        request = dict(url=url, body=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
        pin = coordinator_pin(url)
        try:
            response = CurlHttpTransport().request(**request, timeout_sec=max(1.0, float(timeout)),
                                                  max_response_bytes=MAX_HTTP_RESPONSE_BYTES + 1,
                                                  revocation_best_effort=True, pinned_spki_sha256=pin,
                                                  follow_redirects=pin is None).raise_for_status()
            data = response.content[:MAX_HTTP_RESPONSE_BYTES + 1]
        except CurlHttpError as exc:
            detail = exc.content[:64 * 1024].decode("utf-8", errors="replace").strip()
            raise RemoteHttpError(exc.status_code, detail or f"HTTP {exc.status_code}") from exc
        except (CurlTransportError, OSError, TimeoutError) as exc:
            raise RemoteHttpError(None, f"{type(exc).__name__}: {exc}") from exc
        if len(data) > MAX_HTTP_RESPONSE_BYTES:
            raise ProtocolError(f"HTTP response exceeds {MAX_HTTP_RESPONSE_BYTES} bytes")
        return decode_json_object(data, "HTTP response")


@dataclass(frozen=True)
class RegisteredSession:
    identity: WorkerIdentity
    generation: int


class RemoteWorkerClient:
    def __init__(
        self,
        configuration: WorkerConfiguration,
        operations: WorkspaceOperationRegistry,
        *,
        workspace_path: str,
        display_name: str,
        transport: JsonHttpTransport | None = None,
        logger: logging.Logger | None = None,
        retry_delay_seconds: float = RETRY_DELAY_SECONDS,
        status_callback=None,
        max_concurrent_tasks: int = DEFAULT_MAX_CONCURRENT_TASKS,
    ) -> None:
        if (
            isinstance(max_concurrent_tasks, bool)
            or not isinstance(max_concurrent_tasks, int)
            or not 1 <= max_concurrent_tasks <= MAX_CONCURRENT_TASKS_LIMIT
        ):
            raise ValueError(f"max_concurrent_tasks must be an integer in [1, {MAX_CONCURRENT_TASKS_LIMIT}]")
        self._configuration = configuration
        self._operations = operations
        self._workspace_path = workspace_path
        self._display_name = display_name
        self._transport = transport or JsonHttpTransport()
        self._logger = logger or logging.getLogger(__name__)
        self._retry_delay_seconds = max(0.05, float(retry_delay_seconds))
        self._max_concurrent_tasks = max_concurrent_tasks
        self._stop_event = threading.Event()
        self._session_lock = threading.Lock()
        self._session: RegisteredSession | None = None
        self._heartbeat_thread: threading.Thread | None = None
        self._cancellation_thread: threading.Thread | None = None
        self._active_tasks_lock = threading.Lock()
        self._active_task_cancellations: dict[str, threading.Event] = {}
        self._early_cancellations: dict[str, float] = {}
        self._slots_condition = threading.Condition()
        self._inflight_count = 0
        self._status_callback = status_callback

    @property
    def max_concurrent_tasks(self) -> int:
        return self._max_concurrent_tasks

    def run_forever(self) -> None:
        self._heartbeat_thread = threading.Thread(target=self._heartbeat_loop, name="remote-heartbeat", daemon=True)
        self._heartbeat_thread.start()
        self._cancellation_thread = threading.Thread(target=self._cancellation_loop, name="remote-cancellation", daemon=True)
        self._cancellation_thread.start()
        while not self._stop_event.is_set():
            pending = self._configuration.wait_for_server(self._stop_event)
            if pending is None:
                break
            identity, generation = pending
            try:
                session = self._register(identity, generation)
                if session is None:
                    continue
                self._set_session(session)
                self._poll_session(session)
            except Exception as exc:
                self._logger.exception("AgentPark Remote connection cycle failed for %s", identity.server_url)
                if self._status_callback:
                    self._status_callback(f"连接失败，正在重试：{exc}")
            finally:
                self._clear_session(generation)
            self._stop_event.wait(self._retry_delay_seconds)

    def stop(self) -> None:
        self._stop_event.set()
        with self._active_tasks_lock:
            active_cancellations = list(self._active_task_cancellations.values())
        for cancel_event in active_cancellations:
            cancel_event.set()
        close_pending = getattr(self._operations, "close_pending_transfers", None)
        if callable(close_pending):
            close_pending()
        with self._slots_condition:
            self._slots_condition.notify_all()
        self._configuration.wake()
        for thread in (self._heartbeat_thread, self._cancellation_thread):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=5)

    def _register(self, identity: WorkerIdentity, generation: int) -> RegisteredSession | None:
        response = self._transport.post(
            identity.server_url + "/api/remote-workers/register",
            {
                "protocol_version": PROTOCOL_VERSION,
                "worker_id": identity.worker_id,
                "token": identity.token,
                "display_name": self._display_name,
                "host_kind": "standalone",
                "workspace_path": self._workspace_path,
                "capabilities": list(getattr(self._operations, "advertised_capabilities", self._operations.capabilities)),
            },
            timeout=15.0,
        )
        if response.get("ok") is not True:
            raise ProtocolError("registration response did not report ok=true")
        protocol_version = response.get("protocol_version")
        if isinstance(protocol_version, bool) or protocol_version != PROTOCOL_VERSION:
            raise ProtocolError(f"registration returned unsupported protocol_version: {protocol_version!r}")
        worker_id = response.get("worker_id")
        token = response.get("token")
        if not isinstance(worker_id, str) or not isinstance(token, str):
            raise ProtocolError("registration response worker_id and token must be strings")
        if not self._configuration.apply_registration(generation=generation, worker_id=worker_id, token=token):
            return None
        current, current_generation = self._configuration.snapshot()
        if current_generation != generation:
            return None
        self._logger.info("Connected to %s as %s", current.server_url, self._display_name)
        if self._status_callback:
            self._status_callback(f"已登记到 AgentPark：{current.server_url}")
        return RegisteredSession(identity=current, generation=generation)

    def _poll_session(self, session: RegisteredSession) -> None:
        worker_id = quote(session.identity.worker_id, safe="")
        poll_url = session.identity.server_url + f"/api/remote-workers/{worker_id}/poll"
        with ThreadPoolExecutor(max_workers=self._max_concurrent_tasks, thread_name_prefix="remote-task") as executor:
            while self._is_current(session):
                if not self._acquire_task_slot(session):
                    break
                slot_handed_off = False
                try:
                    response = self._transport.post(
                        poll_url,
                        {"token": session.identity.token, "timeout_seconds": POLL_TIMEOUT_SECONDS},
                        timeout=POLL_TIMEOUT_SECONDS + 10.0,
                    )
                    task = RemoteTask.from_poll_response(response)
                    if task is None:
                        continue
                    cancel_event = self._try_begin_task(task.task_id)
                    if cancel_event is None:
                        self._stop_event.wait(0.01)
                        continue
                    try:
                        executor.submit(self._run_pooled_task, session, task, cancel_event)
                        slot_handed_off = True
                    except BaseException:
                        self._end_task(task.task_id, cancel_event)
                        raise
                finally:
                    if not slot_handed_off:
                        self._release_task_slot()

    def _run_pooled_task(self, session: RegisteredSession, task: RemoteTask, cancel_event: threading.Event) -> None:
        try:
            self._execute_and_submit(session, task, cancel_event=cancel_event)
        except Exception:
            if self._is_current(session):
                self._logger.exception("Failed to submit remote task result for %s", task.task_id)
        finally:
            self._release_task_slot()

    def _execute_and_submit(self, session: RegisteredSession, task: RemoteTask, *, cancel_event: threading.Event | None = None) -> None:
        task_cancel = cancel_event if cancel_event is not None else self._begin_task(task.task_id)
        try:
            result = self._operations.execute(task, cancel_event=task_cancel)
            envelope: dict[str, Any] = {"ok": True, "result": result}
        except Exception as exc:
            self._logger.exception("Remote tool %s failed for task %s", task.tool_name, task.task_id)
            envelope = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        try:
            if not self._is_current(session):
                self._logger.warning("Discarding task result after AgentPark server changed: %s", task.task_id)
                return
            worker_id = quote(session.identity.worker_id, safe="")
            task_id = quote(task.task_id, safe="")
            url = session.identity.server_url + f"/api/remote-workers/{worker_id}/tasks/{task_id}/result"
            response = self._transport.post(url, {"token": session.identity.token, "result": envelope}, timeout=30.0)
            if response.get("ok") is not True:
                raise ProtocolError("task result response did not report ok=true")
        finally:
            self._end_task(task.task_id, task_cancel)

    def _acquire_task_slot(self, session: RegisteredSession) -> bool:
        with self._slots_condition:
            while self._inflight_count >= self._max_concurrent_tasks:
                if not self._is_current(session):
                    return False
                self._slots_condition.wait(timeout=0.1)
            if not self._is_current(session):
                return False
            self._inflight_count += 1
            return True

    def _release_task_slot(self) -> None:
        with self._slots_condition:
            if self._inflight_count > 0:
                self._inflight_count -= 1
            self._slots_condition.notify_all()

    def _cancellation_loop(self) -> None:
        while not self._stop_event.is_set():
            session = self._get_session()
            if session is None or not self._is_current(session):
                self._stop_event.wait(self._retry_delay_seconds)
                continue
            worker_id = quote(session.identity.worker_id, safe="")
            url = session.identity.server_url + f"/api/remote-workers/{worker_id}/cancellations/poll"
            try:
                response = self._transport.post(
                    url,
                    {"token": session.identity.token, "timeout_seconds": CANCELLATION_POLL_TIMEOUT_SECONDS},
                    timeout=CANCELLATION_POLL_TIMEOUT_SECONDS + 10.0,
                )
                require_object(response, "cancellation poll response")
                if response.get("ok") is not True:
                    raise ProtocolError("cancellation poll response did not report ok=true")
                task_ids = response.get("task_ids")
                if not isinstance(task_ids, list) or not all(isinstance(item, str) for item in task_ids):
                    raise ProtocolError("cancellation poll response task_ids must be a string array")
                if self._is_current(session):
                    for task_id in task_ids:
                        self._cancel_task(task_id)
            except Exception:
                if not self._stop_event.is_set() and self._is_current(session):
                    self._logger.exception(
                        "AgentPark Remote cancellation channel failed for %s",
                        session.identity.server_url,
                    )
                    self._stop_event.wait(self._retry_delay_seconds)

    def _prune_early_cancellations_locked(self, now: float) -> None:
        expired = [tid for tid, exp in self._early_cancellations.items() if exp <= now]
        for tid in expired:
            self._early_cancellations.pop(tid, None)
        if len(self._early_cancellations) > 1024:
            for tid, _ in sorted(self._early_cancellations.items(), key=lambda kv: kv[1])[: len(self._early_cancellations) - 1024]:
                self._early_cancellations.pop(tid, None)

    def _begin_task(self, task_id: str) -> threading.Event:
        cancel_event = threading.Event()
        with self._active_tasks_lock:
            self._prune_early_cancellations_locked(time.monotonic())
            if self._early_cancellations.pop(task_id, None) is not None:
                cancel_event.set()
            self._active_task_cancellations[task_id] = cancel_event
        return cancel_event

    def _try_begin_task(self, task_id: str) -> threading.Event | None:
        cancel_event = threading.Event()
        with self._active_tasks_lock:
            self._prune_early_cancellations_locked(time.monotonic())
            if task_id in self._active_task_cancellations:
                return None
            if self._early_cancellations.pop(task_id, None) is not None:
                cancel_event.set()
            self._active_task_cancellations[task_id] = cancel_event
        return cancel_event

    def _cancel_task(self, task_id: str) -> None:
        normalized_task_id = str(task_id or "").strip()
        if not normalized_task_id:
            return
        with self._active_tasks_lock:
            cancel_event = self._active_task_cancellations.get(normalized_task_id)
            if cancel_event is None:
                now = time.monotonic()
                self._prune_early_cancellations_locked(now)
                self._early_cancellations[normalized_task_id] = now + 120.0
                return
        cancel_event.set()

    def _end_task(self, task_id: str, cancel_event: threading.Event) -> None:
        with self._active_tasks_lock:
            if self._active_task_cancellations.get(task_id) is cancel_event:
                self._active_task_cancellations.pop(task_id, None)
            self._early_cancellations.pop(task_id, None)

    def _heartbeat_loop(self) -> None:
        while not self._stop_event.wait(HEARTBEAT_INTERVAL_SECONDS):
            session = self._get_session()
            if session is None or not self._is_current(session):
                continue
            worker_id = quote(session.identity.worker_id, safe="")
            url = session.identity.server_url + f"/api/remote-workers/{worker_id}/heartbeat"
            try:
                response = self._transport.post(
                    url,
                    {"token": session.identity.token},
                    timeout=10.0,
                )
                require_object(response, "heartbeat response")
                if response.get("ok") is not True:
                    raise ProtocolError("heartbeat response did not report ok=true")
            except Exception:
                self._logger.exception("AgentPark Remote heartbeat failed for %s", session.identity.server_url)

    def _is_current(self, session: RegisteredSession) -> bool:
        if self._stop_event.is_set():
            return False
        identity, generation = self._configuration.snapshot()
        return generation == session.generation and identity.server_url == session.identity.server_url

    def _set_session(self, session: RegisteredSession) -> None:
        with self._session_lock:
            self._session = session

    def _get_session(self) -> RegisteredSession | None:
        with self._session_lock:
            return self._session

    def _clear_session(self, generation: int) -> None:
        with self._session_lock:
            if self._session is not None and self._session.generation == generation:
                self._session = None
        close_pending = getattr(self._operations, "close_pending_transfers", None)
        if callable(close_pending):
            close_pending()
        with self._slots_condition:
            self._slots_condition.notify_all()


def default_display_name(workspace_path: str) -> str:
    folder = workspace_path.rstrip("\\/").split("\\")[-1].split("/")[-1] or workspace_path
    return f"{platform.node() or 'Windows PC'} / {folder}"
