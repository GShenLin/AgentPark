"""Node-scoped process lifecycle, independent of native conversation persistence."""
from __future__ import annotations

import atexit
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
import threading
import time

MAX_RESIDENT_SESSION_PROCESSES_PER_NODE = 6

from src.process_broker import (
    BrokerCommitUncertainError,
    BrokerConflictError,
    BrokerStaleWriterError,
    BrokerStreamDisconnectedError,
    BrokerUnavailableError,
)
from src.runtime_cancellation import CancellationSignal, CombinedCancellationSource, raise_if_cancel_requested
from .acp_mux_pool import AcpSharedProcessPool
from .broker_coordinator import (
    broker_list_rows,
    broker_status_entries,
    close_broker_process_by_id,
    close_broker_process_exact,
    close_broker_process_if_idle,
    close_broker_processes_for_installation,
    close_broker_processes_under,
    close_idle_broker_processes,
    inspect_broker_process_liveness,
    list_alive_broker_processes,
    read_session_title,
    select_sibling_eviction_victim,
)
from .contracts import AcpStatePersistError, HarnessAdapter, HarnessContext, HarnessDetachRequested, HarnessTurnError
from .install_manager import runtime_installations, runtime_lease
from .registry import create_adapter


@dataclass
class _Process:
    harness_id: str
    adapter: HarnessAdapter
    operation: threading.Lock = field(default_factory=threading.Lock)
    stop_operation: threading.Lock = field(default_factory=threading.Lock)
    guard: threading.RLock = field(default_factory=threading.RLock)
    cancel: CancellationSignal = field(default_factory=CancellationSignal)
    detach_signal: CancellationSignal = field(default_factory=CancellationSignal)
    stopping: bool = False
    state: str = "stopped"
    error: str = ""
    context: HarnessContext | None = None
    wanted: bool = False
    installation_lease: ExitStack | None = None
    installations: tuple[str, ...] = ()
    last_used_at: float = 0.0
    superseded_process_id: str = ""

    @property
    def installation(self) -> str:
        return self.installations[0] if self.installations else ""


class HarnessProcesses:
    _instance = None
    _lock = threading.RLock()

    def __init__(self):
        self.processes: dict[Path, _Process] = {}
        self.lock = threading.RLock()

    @classmethod
    def instance(cls):
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
                atexit.register(cls._instance.detach_all)
            return cls._instance

    def _entry(self, harness_id, directory):
        key = Path(directory).resolve()
        with self.lock:
            entry = self.processes.get(key)
            if entry is None:
                entry = self.processes[key] = _Process(harness_id, create_adapter(harness_id))
            elif entry.harness_id != harness_id:
                raise ValueError("Stop and remove the old Harness process before changing node type.")
            return entry

    @staticmethod
    def _release_installation_lease(entry: _Process) -> None:
        if entry.installation_lease is not None:
            lease = entry.installation_lease
            entry.installation_lease = None
            lease.close()

    def _reconcile_dead_ready(self, entry: _Process) -> None:
        with entry.guard:
            if entry.state != "ready" or entry.adapter.is_alive():
                return
        if not entry.operation.acquire(blocking=False):
            return
        try:
            with entry.guard:
                if entry.state != "ready" or entry.adapter.is_alive():
                    return
                client = getattr(entry.adapter, "client", None)
                if bool(getattr(client, "expected_broker_exit", False)):
                    self._detach(entry, ack_cursor=False, clear_ownership=True)
                    entry.state, entry.error = "stopped", ""
                else:
                    self._release_installation_lease(entry)
                    entry.state, entry.error = "error", "Harness process exited unexpectedly."
        finally:
            entry.operation.release()

    def status(self, directory):
        target = Path(directory).resolve()
        with self.lock:
            entry = self.processes.get(target)
        if entry is None:
            for path, broker_status in broker_status_entries():
                if path == target:
                    return broker_status
            return {"state": "stopped", "error": ""}
        self._reconcile_dead_ready(entry)
        with entry.guard:
            if entry.state == "stopped":
                for path, broker_status in broker_status_entries():
                    if path == target:
                        return broker_status
            return {"state": entry.state, "error": entry.error}

    def _check_not_superseded(self, entry: _Process) -> None:
        with entry.guard:
            superseded_id = entry.superseded_process_id
        if not superseded_id:
            return
        liveness = inspect_broker_process_liveness(superseded_id)
        if liveness == "alive":
            raise BrokerStaleWriterError(
                f"Control plane lost writer ownership of live Broker process {superseded_id}."
            )
        if liveness == "unknown":
            raise BrokerUnavailableError(
                f"Cannot verify liveness of superseded Broker process {superseded_id}; retaining stale-writer fence."
            )
        with entry.guard:
            if entry.superseded_process_id == superseded_id:
                entry.superseded_process_id = ""
        if getattr(entry.adapter, "superseded_process_id", "") == superseded_id:
            entry.adapter.superseded_process_id = ""

    def _evict_idle_sibling_sessions(self, directory: Path) -> None:
        if directory.parent.name != "sessions":
            return
        sessions_root = directory.parent
        skipped_broker_ids: set[str] = set()
        while True:
            with self.lock:
                local_siblings = [
                    (path, entry)
                    for path, entry in self.processes.items()
                    if path.parent == sessions_root and path != directory
                ]
            victim_local, victim_broker = select_sibling_eviction_victim(
                directory,
                local_siblings=local_siblings,
                skipped_broker_ids=skipped_broker_ids,
                max_sessions=MAX_RESIDENT_SESSION_PROCESSES_PER_NODE,
            )
            if victim_local is not None:
                self.forget(victim_local)
            elif victim_broker is not None:
                bpath, proc_id, gen, require_unattached = victim_broker
                if close_broker_process_if_idle(proc_id, gen, require_unattached=require_unattached):
                    with self.lock:
                        tracked = self.processes.get(bpath)
                    if tracked is not None and not require_unattached:
                        self.detach(bpath)
                        with self.lock:
                            if self.processes.get(bpath) is tracked and tracked.state == "stopped":
                                self.processes.pop(bpath, None)
                else:
                    skipped_broker_ids.add(proc_id)
            else:
                return

    def _paths_under(self, directory) -> list[Path]:
        root = Path(directory).resolve()
        sessions_root = root / "sessions"
        with self.lock:
            return [
                path for path in list(self.processes)
                if path == root or path.is_relative_to(sessions_root)
            ]

    def status_tree(self, directory) -> dict:
        return self.status_trees([str(directory)])[str(directory)]

    def status_trees(self, directories: list[str]) -> dict[str, dict]:
        """Compute status_tree for many node directories with a single process-table snapshot."""
        priority = {"stopped": 0, "error": 1, "stopping": 2, "ready": 3, "starting": 4, "running": 5}
        with self.lock:
            snapshot = list(self.processes.items())
        resolved_status: list[tuple[Path, dict]] = []
        active_local: set[Path] = set()
        for path, entry in snapshot:
            self._reconcile_dead_ready(entry)
            with entry.guard:
                current_status = {"state": entry.state, "error": entry.error}
                if entry.state != "stopped":
                    active_local.add(path)
                resolved_status.append((path, current_status))
        for path, broker_status in broker_status_entries():
            if path not in active_local:
                resolved_status.append((path, broker_status))
        results: dict[str, dict] = {}
        for directory in directories:
            root = Path(directory).resolve()
            sessions_root = root / "sessions"
            best = {"state": "stopped", "error": ""}
            for path, current in resolved_status:
                if path == root or path.is_relative_to(sessions_root):
                    if priority.get(current["state"], -1) >= priority.get(best["state"], -1):
                        if current["state"] != best["state"] or current["error"]:
                            best = current
            results[directory] = best
        return results

    @contextmanager
    def _prepared(self, entry: _Process, context: HarnessContext):
        installation = entry.harness_id
        if installation == "acp_agent":
            from .config import resolve_acp_target_installation
            installation = resolve_acp_target_installation(context)
            context = replace(context, values={**context.values, "_leased_installation": installation})
        installations = runtime_installations(installation)
        if entry.installations and entry.installations != installations:
            self._close(entry)
        entry.installations = installations
        with runtime_lease(installation) as leases:
            with entry.guard:
                entry.state, entry.error = "starting", ""
            if entry.installation_lease is None:
                entry.installation_lease = leases.pop_all()
            entry.adapter.prepare(context)
            yield context

    def execute(self, harness_id: str, context: HarnessContext, text: str | None = None, *, _restore=False):
        target_dir = Path(context.node_directory).resolve()
        self._evict_idle_sibling_sessions(target_dir)
        entry = self._entry(harness_id, target_dir)
        with entry.guard:
            if _restore and not entry.wanted:
                return None
            if entry.stopping:
                raise RuntimeError("Harness process is stopping.")
            entry.last_used_at = time.time()
            generation = entry.cancel
            detach_gen = entry.detach_signal
            entry.wanted = True
            entry.context = replace(context, values={key: value for key, value in context.values.items()
                if key in {"graph_id", "node_instance_id", "node_id", "access_role", "provider_id", "model",
                           "auth_mode", "native_model", "connect_agentpark_mcp", "mcp_servers", "approval_mode",
                           "working_path", "instruction", "reasoning_effort", "sandbox",
                           "permission_mode", "web_search", "native_mode", "native_auto_approve",
                           "acp_config", "agent_mode", "inherit_mcp_servers", "command",
                           "session_id", "active_group_dispatch_id", "group_chat_id"}})
        source = CombinedCancellationSource((generation,
            context.values.get("cancel_event") or context.values.get("cancel_check")))
        context = replace(context, values={**context.values, "cancel_event": source, "detach_event": detach_gen})
        while not entry.operation.acquire(timeout=0.1):
            if detach_gen.is_set():
                raise HarnessDetachRequested("Control-plane detach requested while awaiting session lock.")
            raise_if_cancel_requested(source)
        try:
            self._check_not_superseded(entry)
            if detach_gen.is_set():
                raise HarnessDetachRequested("Control-plane detach requested.")
            raise_if_cancel_requested(source)
            with self._prepared(entry, context) as prepared_context:
                if detach_gen.is_set():
                    raise HarnessDetachRequested("Control-plane detach requested.")
                raise_if_cancel_requested(source)
                if text is None:
                    return None
                from src.conversation_import.runtime import harness_memory_context
                text = harness_memory_context(context.node_directory) + text
                with entry.guard:
                    entry.state = "running"
                return entry.adapter.run(text, prepared_context)
        except BrokerStaleWriterError:
            superseded_id = str(getattr(entry.adapter, "superseded_process_id", "") or "")
            if superseded_id:
                with entry.guard:
                    entry.superseded_process_id = superseded_id
            self._detach(entry, ack_cursor=False, clear_ownership=True)
            with entry.guard:
                entry.state, entry.error = "stopped", ""
            raise
        except (
            BrokerCommitUncertainError,
            BrokerConflictError,
            BrokerStreamDisconnectedError,
            BrokerUnavailableError,
            AcpStatePersistError,
        ):
            self._detach(entry, ack_cursor=False, clear_ownership=False)
            with entry.guard:
                entry.state, entry.error = "stopped", ""
            raise
        except HarnessDetachRequested:
            self._detach(entry, ack_cursor=True, clear_ownership=True)
            with entry.guard:
                entry.state, entry.error = "stopped", ""
            raise
        except HarnessTurnError as exc:
            client = getattr(entry.adapter, "client", None)
            if entry.adapter.is_alive() and getattr(client, "protocol_clean", True):
                with entry.guard:
                    entry.error = str(exc)
                raise
            with entry.guard:
                entry.state, entry.error = "error", str(exc)
            self._close(entry)
            raise
        except BaseException as exc:
            with entry.guard:
                entry.state, entry.error = "error", str(exc)
            self._close(entry)
            raise
        finally:
            with entry.guard:
                entry.last_used_at = time.time()
                if entry.stopping:
                    entry.state = "stopping"
                elif entry.state != "error":
                    entry.state = "ready" if entry.adapter.is_alive() else "stopped"
            entry.operation.release()

    def peek_adapter(self, directory):
        with self.lock:
            entry = self.processes.get(Path(directory).resolve())
        if entry is None:
            return None
        return entry.adapter if entry.adapter.is_alive() else None

    def run_live_control(self, harness_id: str, context: HarnessContext, action):
        target_dir = Path(context.node_directory).resolve()
        self._evict_idle_sibling_sessions(target_dir)
        entry = self._entry(harness_id, target_dir)
        if not entry.operation.acquire(blocking=False):
            raise RuntimeError("Session is currently busy.")
        try:
            self._check_not_superseded(entry)
            with entry.guard:
                if entry.stopping:
                    raise RuntimeError("Harness process is stopping.")
                entry.last_used_at = time.time()
                entry.wanted = True
                entry.context = context
                context = replace(context, values={**context.values, "detach_event": entry.detach_signal})
            with self._prepared(entry, context):
                return action(entry.adapter)
        except BrokerStaleWriterError:
            superseded_id = str(getattr(entry.adapter, "superseded_process_id", "") or "")
            if superseded_id:
                with entry.guard:
                    entry.superseded_process_id = superseded_id
            self._detach(entry, ack_cursor=False, clear_ownership=True)
            with entry.guard:
                entry.state, entry.error = "stopped", ""
            raise
        except (
            BrokerCommitUncertainError,
            BrokerConflictError,
            BrokerStreamDisconnectedError,
            BrokerUnavailableError,
            AcpStatePersistError,
        ):
            self._detach(entry, ack_cursor=False, clear_ownership=False)
            with entry.guard:
                entry.state, entry.error = "stopped", ""
            raise
        except HarnessDetachRequested:
            self._detach(entry, ack_cursor=True, clear_ownership=True)
            with entry.guard:
                entry.state, entry.error = "stopped", ""
            raise
        except BaseException as exc:
            with entry.guard:
                entry.state, entry.error = "error", str(exc)
            self._close(entry)
            raise
        finally:
            with entry.guard:
                entry.last_used_at = time.time()
                if entry.stopping:
                    entry.state = "stopping"
                elif entry.state != "error":
                    entry.state = "ready" if entry.adapter.is_alive() else "stopped"
            entry.operation.release()

    def stop(self, directory, *, for_update=False):
        target = Path(directory).resolve()
        with self.lock:
            entry = self.processes.get(target)
        if entry is None:
            close_broker_process_exact(target)
            return
        with entry.stop_operation:
            with entry.guard:
                if not for_update:
                    entry.wanted = False
                entry.stopping, entry.state = True, "stopping"
                entry.cancel.set()
            with entry.operation:
                try:
                    self._close(entry, clear_ownership=True)
                    close_broker_process_exact(target)
                except BaseException as exc:
                    with entry.guard:
                        entry.state, entry.error = "error", str(exc)
                    raise
                else:
                    with entry.guard:
                        entry.state, entry.error = "stopped", ""
                        entry.superseded_process_id = ""
                    if hasattr(entry.adapter, "superseded_process_id"):
                        entry.adapter.superseded_process_id = ""
                finally:
                    with entry.guard:
                        entry.cancel = CancellationSignal()
                        entry.stopping = False

    def detach(self, directory):
        with self.lock:
            entry = self.processes.get(Path(directory).resolve())
        if entry is None:
            return
        with entry.stop_operation:
            with entry.guard:
                entry.wanted = False
                entry.stopping, entry.state = True, "stopping"
                entry.detach_signal.set()
            with entry.operation:
                try:
                    self._detach(entry)
                finally:
                    with entry.guard:
                        entry.state, entry.error = "stopped", ""
                        entry.detach_signal = CancellationSignal()
                        entry.stopping = False

    @staticmethod
    def _detach(entry, *, ack_cursor: bool = True, clear_ownership: bool = True):
        try:
            detach_fn = getattr(entry.adapter, "detach", None)
            if callable(detach_fn):
                try:
                    detach_fn(ack_cursor=ack_cursor, clear_ownership=clear_ownership)
                except TypeError:
                    detach_fn()
            else:
                entry.adapter.close()
        finally:
            if entry.installation_lease is not None:
                lease = entry.installation_lease
                entry.installation_lease = None
                lease.close()

    @staticmethod
    def _close(entry, *, clear_ownership: bool = False):
        try:
            try:
                entry.adapter.close(clear_ownership=clear_ownership)
            except TypeError:
                entry.adapter.close()
        finally:
            if entry.installation_lease is not None:
                lease = entry.installation_lease
                entry.installation_lease = None
                lease.close()

    def detach_all(self, harness_id=None):
        with self.lock:
            paths = [path for path, entry in self.processes.items()
                     if harness_id is None or entry.installation == harness_id]
        for path in paths:
            self.detach(path)
        AcpSharedProcessPool.instance().detach_all(harness_id)

    def close_all(self, harness_id=None):
        with self.lock:
            paths = [path for path, entry in self.processes.items()
                     if harness_id is None or entry.installation == harness_id]
        for path in paths:
            self.stop(path)
        AcpSharedProcessPool.instance().close_all(harness_id)

    def list(self, harness_id=None):
        with self.lock:
            entries = list(self.processes.items())
        now = time.time()
        broker_snapshot = list_alive_broker_processes()
        broker_by_id = {
            str(proc.get("process_id") or ""): proc
            for proc in broker_snapshot
            if proc.get("process_id")
        }
        rows = []
        tracked_active: set[Path] = set()
        tracked_broker_ids: set[str] = set()

        for shared in AcpSharedProcessPool.instance().snapshot_processes(harness_id):
            bproc = broker_by_id.get(shared.broker_process_id) if shared.broker_process_id else None
            if shared.broker_process_id:
                tracked_broker_ids.add(shared.broker_process_id)
            busy = shared.has_running_session()
            sessions_payload = []
            for snap in shared.session_snapshots():
                nd = str(snap.get("node_directory") or "").strip()
                if nd:
                    try:
                        tracked_active.add(Path(nd).resolve())
                    except OSError:
                        pass
                s_state = str(snap.get("state") or "ready")
                s_used = float(snap.get("last_used_at") or now)
                sessions_payload.append({
                    "graph_id": str(snap.get("graph_id") or "default"),
                    "node_id": str(snap.get("node_id") or ""),
                    "session_id": str(snap.get("session_id") or ""),
                    "session_title": read_session_title(Path(nd)) if nd else "",
                    "state": s_state,
                    "idle_seconds": 0 if s_state in {"running", "starting"} else max(0, int(now - s_used)),
                })
            last_used = max(
                float(shared.last_used_at or now),
                float(bproc.get("last_used_at") or 0.0) if isinstance(bproc, dict) else 0.0,
            )
            unique_nodes = {item["node_id"] for item in sessions_payload if item.get("node_id")}
            unique_graphs = {item["graph_id"] for item in sessions_payload if item.get("graph_id")}
            display_node = next(iter(unique_nodes)) if len(unique_nodes) == 1 else shared.target_id
            display_graph = next(iter(unique_graphs)) if len(unique_graphs) == 1 else "shared"
            rows.append({
                "harness_id": shared.installation,
                "graph_id": display_graph,
                "node_id": display_node,
                "state": "running" if busy else "ready",
                "error": "",
                "pid": bproc.get("pid") if isinstance(bproc, dict) else shared.pid,
                "process_id": shared.broker_process_id or shared.pool_key,
                "shared": True,
                "attached": True,
                "idle_seconds": 0 if busy else max(0, int(now - last_used)),
                "sessions": sessions_payload,
            })

        for path, entry in entries:
            if harness_id is not None and entry.installation != harness_id:
                continue
            if path in tracked_active:
                continue
            status = self.status(path)
            if status["state"] == "stopped" or entry.context is None:
                continue
            tracked_active.add(path)
            client = getattr(entry.adapter, "client", None)
            proc_id = str(getattr(client, "broker_process_id", "") or "")
            if proc_id:
                tracked_broker_ids.add(proc_id)
            bproc = broker_by_id.get(proc_id) if proc_id else None
            pid = bproc.get("pid") if isinstance(bproc, dict) else None
            if pid is None:
                raw_proc = getattr(client, "process", None)
                if raw_proc is not None and getattr(raw_proc, "pid", None):
                    pid = int(raw_proc.pid)
            with entry.guard:
                used_at = float(entry.last_used_at or now)
            values = entry.context.values
            row = {
                "harness_id": entry.installation,
                "graph_id": values.get("graph_id", "default"),
                "node_id": values.get("node_instance_id") or values.get("node_id") or path.name,
                **status,
                "pid": pid,
                "process_id": proc_id,
                "shared": False,
                "attached": True,
                "idle_seconds": 0 if status["state"] in {"running", "starting"} else max(0, int(now - used_at)),
            }
            if path.parent.name == "sessions":
                row["session_id"] = path.name
                title = read_session_title(path)
                if title:
                    row["session_title"] = title
            rows.append(row)
        rows.extend(
            broker_list_rows(
                tracked_paths=tracked_active,
                tracked_broker_ids=tracked_broker_ids,
                harness_id=harness_id,
                snapshot=broker_snapshot,
            )
        )
        return rows

    def stop_process_by_id(self, process_id: str) -> bool:
        target = str(process_id or "").strip()
        if not target:
            return False
        if AcpSharedProcessPool.instance().close_by_process_id(target):
            with self.lock:
                dead_paths = [
                    path for path, entry in self.processes.items()
                    if getattr(getattr(entry.adapter, "client", None), "broker_process_id", "") == target
                    or getattr(getattr(getattr(entry.adapter, "client", None), "shared", None), "pool_key", "") == target
                ]
            for path in dead_paths:
                self.stop(path)
            return True
        with self.lock:
            matched_paths = [
                path for path, entry in self.processes.items()
                if getattr(getattr(entry.adapter, "client", None), "broker_process_id", "") == target
                or getattr(getattr(getattr(entry.adapter, "client", None), "shared", None), "pool_key", "") == target
            ]
        if matched_paths:
            for path in matched_paths:
                self.stop(path)
            return True
        return close_broker_process_by_id(target)

    def cleanup_idle(self, harness_id: str | None = None) -> int:
        closed = 0
        with self.lock:
            candidates = list(self.processes.items())
        mux_alive_before = {
            path for path, entry in candidates
            if (harness_id is None or entry.installation == harness_id)
            and getattr(getattr(entry.adapter, "client", None), "is_multiplexed", False)
            and entry.adapter.is_alive()
        }
        closed_shared = AcpSharedProcessPool.instance().close_idle(harness_id)
        closed += closed_shared

        for path, entry in candidates:
            if harness_id is not None and entry.installation != harness_id:
                continue
            client = getattr(entry.adapter, "client", None)
            is_mux = bool(getattr(client, "is_multiplexed", False))
            if is_mux and entry.adapter.is_alive():
                continue
            self._reconcile_dead_ready(entry)
            with entry.guard:
                state = entry.state
                stopping = entry.stopping
            if stopping or state in {"running", "starting", "stopping", "stopped"}:
                continue
            self.stop(path)
            if path not in mux_alive_before:
                closed += 1

        closed += close_idle_broker_processes(harness_id)
        return closed

    def suspend_type(self, harness_id):
        with self.lock:
            paths = [path for path, entry in self.processes.items() if harness_id in entry.installations
                     and entry.context is not None and entry.wanted]
        for path in paths:
            self.stop(path, for_update=True)
        AcpSharedProcessPool.instance().close_installation(harness_id)
        close_broker_processes_for_installation(harness_id)
        return paths

    def restore(self, paths):
        failures = []
        for path in paths:
            with self.lock:
                entry = self.processes.get(path)
            if entry is None or not entry.wanted:
                continue
            try:
                self.execute(entry.harness_id, entry.context, _restore=True)
            except Exception as exc:
                failures.append({"node_id": path.name, "error": str(exc)})
        return failures

    def stop_under(self, directory, *, for_update=False):
        for path in self._paths_under(directory):
            self.stop(path, for_update=for_update)
        close_broker_processes_under(Path(directory).resolve())

    def forget(self, directory):
        self.stop(directory)
        with self.lock:
            self.processes.pop(Path(directory).resolve(), None)

    def forget_under(self, directory):
        for path in self._paths_under(directory):
            self.forget(path)
        close_broker_processes_under(Path(directory).resolve())
