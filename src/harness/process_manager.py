"""Node-scoped process lifecycle, independent of native conversation persistence."""
from __future__ import annotations

import atexit
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
import threading
import time

MAX_RESIDENT_SESSION_PROCESSES_PER_NODE = 6

from src.runtime_cancellation import CancellationSignal, CombinedCancellationSource, raise_if_cancel_requested
from .contracts import HarnessAdapter, HarnessContext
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
    stopping: bool = False
    state: str = "stopped"
    error: str = ""
    context: HarnessContext | None = None
    wanted: bool = False
    installation_lease: ExitStack | None = None
    installations: tuple[str, ...] = ()
    last_used_at: float = 0.0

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
                atexit.register(cls._instance.close_all)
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

    def status(self, directory):
        with self.lock:
            entry = self.processes.get(Path(directory).resolve())
        if entry is None:
            return {"state": "stopped", "error": ""}
        with entry.guard:
            if entry.state == "ready" and not entry.adapter.is_alive():
                entry.state, entry.error = "error", "Harness process exited unexpectedly."
            return {"state": entry.state, "error": entry.error}

    def _evict_idle_sibling_sessions(self, directory: Path) -> None:
        if directory.parent.name != "sessions":
            return
        sessions_root = directory.parent
        while True:
            victim: Path | None = None
            with self.lock:
                siblings = [
                    (path, entry)
                    for path, entry in self.processes.items()
                    if path.parent == sessions_root and path != directory
                ]
                projected_total = len(siblings) + 1
                if projected_total <= MAX_RESIDENT_SESSION_PROCESSES_PER_NODE:
                    return
                oldest_time: float | None = None
                for path, entry in siblings:
                    with entry.guard:
                        if entry.stopping or entry.state in {"running", "starting", "stopping"}:
                            continue
                        used_at = entry.last_used_at
                    if oldest_time is None or used_at < oldest_time:
                        oldest_time = used_at
                        victim = path
            if victim is None:
                return
            self.forget(victim)

    def _paths_under(self, directory) -> list[Path]:
        root = Path(directory).resolve()
        sessions_root = root / "sessions"
        with self.lock:
            return [
                path for path in list(self.processes)
                if path == root or path.is_relative_to(sessions_root)
            ]

    def status_tree(self, directory) -> dict:
        priority = {"stopped": 0, "error": 1, "stopping": 2, "ready": 3, "starting": 4, "running": 5}
        best = {"state": "stopped", "error": ""}
        for path in self._paths_under(directory):
            current = self.status(path)
            if priority.get(current["state"], -1) >= priority.get(best["state"], -1):
                if current["state"] != best["state"] or current["error"]:
                    best = current
        return best

    def status_trees(self, directories: list[str]) -> dict[str, dict]:
        """Compute status_tree for many node directories with a single process-table snapshot."""
        priority = {"stopped": 0, "error": 1, "stopping": 2, "ready": 3, "starting": 4, "running": 5}
        with self.lock:
            snapshot = list(self.processes.items())
        resolved_status: list[tuple[Path, dict]] = []
        for path, entry in snapshot:
            with entry.guard:
                if entry.state == "ready" and not entry.adapter.is_alive():
                    entry.state, entry.error = "error", "Harness process exited unexpectedly."
                resolved_status.append((path, {"state": entry.state, "error": entry.error}))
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
                # Retain these locks between turns until the child is closed.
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
            entry.last_used_at = time.monotonic()
            generation = entry.cancel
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
        context = replace(context, values={**context.values, "cancel_event": source})
        while not entry.operation.acquire(timeout=0.1):
            raise_if_cancel_requested(source)
        try:
            raise_if_cancel_requested(source)
            with self._prepared(entry, context) as prepared_context:
                raise_if_cancel_requested(source)
                if text is None:
                    return None
                from src.conversation_import.runtime import harness_memory_context
                text = harness_memory_context(context.node_directory) + text
                with entry.guard:
                    entry.state = "running"
                return entry.adapter.run(text, prepared_context)
        except BaseException as exc:
            with entry.guard:
                entry.state, entry.error = "error", str(exc)
            self._close(entry)
            raise
        finally:
            with entry.guard:
                entry.last_used_at = time.monotonic()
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
            with entry.guard:
                if entry.stopping:
                    raise RuntimeError("Harness process is stopping.")
                entry.last_used_at = time.monotonic()
                entry.wanted = True
                entry.context = context
            with self._prepared(entry, context):
                return action(entry.adapter)
        except BaseException as exc:
            with entry.guard:
                entry.state, entry.error = "error", str(exc)
            self._close(entry)
            raise
        finally:
            with entry.guard:
                entry.last_used_at = time.monotonic()
                if entry.stopping:
                    entry.state = "stopping"
                elif entry.state != "error":
                    entry.state = "ready" if entry.adapter.is_alive() else "stopped"
            entry.operation.release()

    def stop(self, directory, *, for_update=False):
        with self.lock:
            entry = self.processes.get(Path(directory).resolve())
        if entry is None:
            return
        with entry.stop_operation:
            with entry.guard:
                if not for_update:
                    entry.wanted = False
                entry.stopping, entry.state = True, "stopping"
                entry.cancel.set()
            with entry.operation:
                try:
                    self._close(entry)
                except BaseException as exc:
                    with entry.guard:
                        entry.state, entry.error = "error", str(exc)
                    raise
                else:
                    with entry.guard:
                        entry.state, entry.error = "stopped", ""
                finally:
                    with entry.guard:
                        entry.cancel = CancellationSignal()
                        entry.stopping = False

    @staticmethod
    def _close(entry):
        try:
            entry.adapter.close()
        finally:
            if entry.installation_lease is not None:
                lease = entry.installation_lease
                entry.installation_lease = None
                lease.close()

    def close_all(self, harness_id=None):
        with self.lock:
            paths = [path for path, entry in self.processes.items()
                     if harness_id is None or entry.installation == harness_id]
        for path in paths:
            self.stop(path)

    def list(self, harness_id=None):
        with self.lock:
            entries = list(self.processes.items())
        rows = []
        for path, entry in entries:
            if harness_id is not None and entry.installation != harness_id:
                continue
            status = self.status(path)
            if status["state"] == "stopped" or entry.context is None:
                continue
            values = entry.context.values
            row = {"harness_id": entry.installation, "graph_id": values.get("graph_id", "default"),
                   "node_id": values.get("node_instance_id") or values.get("node_id") or path.name,
                   **status}
            if path.parent.name == "sessions":
                row["session_id"] = path.name
            rows.append(row)
        return rows

    def suspend_type(self, harness_id):
        with self.lock:
            paths = [path for path, entry in self.processes.items() if harness_id in entry.installations
                     and entry.context is not None and entry.wanted]
        for path in paths:
            self.stop(path, for_update=True)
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

    def forget(self, directory):
        self.stop(directory)
        with self.lock:
            self.processes.pop(Path(directory).resolve(), None)

    def forget_under(self, directory):
        for path in self._paths_under(directory):
            self.forget(path)
