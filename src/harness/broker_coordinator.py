"""Process Broker discovery, exact/subtree stop, and status reconciliation for HarnessProcesses."""
from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Any

from src.process_broker import (
    BrokerError,
    ProcessBrokerClient,
    is_process_broker_enabled,
    peek_running_process_broker,
)
from src.process_broker.workspace import peek_cached_process_broker_endpoint, resolve_broker_workspace_root


def list_alive_broker_processes() -> list[dict[str, Any]]:
    broker = peek_running_process_broker()
    if broker is None:
        return []
    processes = broker.list_processes()
    return [proc for proc in processes if isinstance(proc, dict) and proc.get("alive") is True]


def broker_node_directory(proc: dict[str, Any]) -> Path | None:
    meta = proc.get("metadata")
    if not isinstance(meta, dict):
        return None
    raw = meta.get("node_directory")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return Path(raw).resolve()
    except OSError:
        return None


def _broker_proc_is_busy(proc: dict[str, Any]) -> bool:
    inflight = proc.get("rpc_inflight")
    if isinstance(inflight, dict) and inflight:
        return True
    meta = proc.get("metadata")
    if isinstance(meta, dict):
        meta_inflight = meta.get("acp_inflight_requests")
        if isinstance(meta_inflight, dict) and meta_inflight:
            return True
        if meta.get("harness_id") == "acp_agent" and meta.get("acp_ready") is not True:
            return True
    return False


def broker_status_entries(snapshot: list[dict[str, Any]] | None = None) -> list[tuple[Path, dict[str, str]]]:
    procs = list_alive_broker_processes() if snapshot is None else snapshot
    entries: list[tuple[Path, dict[str, str]]] = []
    for proc in procs:
        path = broker_node_directory(proc)
        if path is not None:
            state = "running" if _broker_proc_is_busy(proc) else "ready"
            entries.append((path, {"state": state, "error": ""}))
    return entries


def read_session_title(directory: Path) -> str:
    """Read a short human-readable title from session.json if present."""
    try:
        sf = Path(directory) / "session.json"
        if not sf.is_file():
            return ""
        data = json.loads(sf.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return ""
        raw = " ".join(str(data.get("title") or "").split())
        return raw[:80]
    except Exception:
        return ""


def _idle_seconds_for(proc: dict[str, Any], *, busy: bool, now: float) -> int:
    if busy:
        return 0
    ts = float(proc.get("last_used_at") or proc.get("created_at") or now)
    return max(0, int(now - ts))


def _enrich_shared_sessions(raw_sessions: Any, *, now: float) -> list[dict[str, Any]]:
    if not isinstance(raw_sessions, list):
        return []
    result: list[dict[str, Any]] = []
    for item in raw_sessions:
        if not isinstance(item, dict):
            continue
        nd = str(item.get("node_directory") or "").strip()
        state = str(item.get("state") or "ready")
        last_used = float(item.get("last_used_at") or now)
        result.append({
            "graph_id": str(item.get("graph_id") or "default"),
            "node_id": str(item.get("node_id") or ""),
            "session_id": str(item.get("session_id") or ""),
            "session_title": read_session_title(Path(nd)) if nd else "",
            "state": state,
            "idle_seconds": 0 if state in {"running", "starting"} else max(0, int(now - last_used)),
        })
    return result


def broker_list_rows(
    *,
    tracked_paths: set[Path],
    tracked_broker_ids: set[str] | None = None,
    harness_id: str | None = None,
    snapshot: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    procs = list_alive_broker_processes() if snapshot is None else snapshot
    tracked_ids = tracked_broker_ids or set()
    now = time.time()
    rows: list[dict[str, Any]] = []
    for proc in procs:
        proc_id = str(proc.get("process_id") or "")
        if proc_id and proc_id in tracked_ids:
            continue
        meta = proc.get("metadata")
        if not isinstance(meta, dict):
            continue
        installation = str(meta.get("installation") or meta.get("harness_id") or "").strip()
        if harness_id is not None and installation != harness_id:
            continue
        busy = _broker_proc_is_busy(proc)
        attached = int(proc.get("subscriber_count") or 0) > 0
        idle_seconds = _idle_seconds_for(proc, busy=busy, now=now)
        if meta.get("acp_shared") is True:
            sessions_payload = _enrich_shared_sessions(meta.get("shared_sessions"), now=now)
            unique_nodes = {item["node_id"] for item in sessions_payload if item.get("node_id")}
            unique_graphs = {item["graph_id"] for item in sessions_payload if item.get("graph_id")}
            display_node = next(iter(unique_nodes)) if len(unique_nodes) == 1 else str(meta.get("acp_target_id") or installation)
            display_graph = next(iter(unique_graphs)) if len(unique_graphs) == 1 else "shared"
            rows.append({
                "harness_id": installation,
                "graph_id": display_graph,
                "node_id": display_node,
                "state": "running" if busy else "ready",
                "error": "",
                "pid": proc.get("pid"),
                "process_id": proc_id,
                "shared": True,
                "attached": attached,
                "idle_seconds": idle_seconds,
                "sessions": sessions_payload,
            })
            continue
        path = broker_node_directory(proc)
        if path is None or path in tracked_paths:
            continue
        row: dict[str, Any] = {
            "harness_id": installation,
            "graph_id": str(meta.get("graph_id") or "default"),
            "node_id": str(meta.get("node_id") or path.name),
            "state": "running" if busy else "ready",
            "error": "",
            "pid": proc.get("pid"),
            "process_id": proc_id,
            "shared": False,
            "attached": attached,
            "idle_seconds": idle_seconds,
        }
        if path.parent.name == "sessions":
            row["session_id"] = path.name
            title = read_session_title(path)
            if title:
                row["session_title"] = title
        rows.append(row)
    return rows


def close_broker_process_by_id(process_id: str) -> bool:
    target = str(process_id or "").strip()
    if not target:
        return False
    broker = peek_running_process_broker(allow_draining=True)
    if broker is None:
        return False
    return broker.close_process(process_id=target, force_admin=True)


def close_idle_broker_processes(harness_id: str | None = None) -> int:
    broker = peek_running_process_broker()
    if broker is None:
        return 0
    closed = 0
    for proc in list_alive_broker_processes():
        meta = proc.get("metadata")
        if not isinstance(meta, dict):
            continue
        if harness_id is not None:
            installation = str(meta.get("installation") or meta.get("harness_id") or "").strip()
            installs = meta.get("installations")
            matches = installation == harness_id or (isinstance(installs, list) and harness_id in installs)
            if not matches:
                continue
        if _broker_proc_is_busy(proc):
            continue
        proc_id = str(proc.get("process_id") or "")
        gen = int(proc.get("writer_generation") or 1)
        if proc_id and broker.close_process(
            process_id=proc_id,
            writer_generation=gen,
            force_admin=True,
            require_idle=True,
            require_unattached=False,
        ):
            closed += 1
    return closed


def close_broker_process_exact(directory: Path) -> int:
    broker = peek_running_process_broker(allow_draining=True)
    if broker is None:
        return 0
    target = Path(directory).resolve()
    closed = 0
    for proc in broker.list_processes():
        if broker_node_directory(proc) == target:
            if broker.close_process(process_id=str(proc["process_id"]), force_admin=True):
                closed += 1
    return closed


def inspect_broker_process_liveness(process_id: str) -> str:
    """Return 'alive', 'dead' (authoritatively confirmed), or 'unknown' (transient probe/broker/state fault)."""
    if not process_id or not is_process_broker_enabled():
        return "dead"
    root = resolve_broker_workspace_root()
    cached_ep = peek_cached_process_broker_endpoint(root)
    client = ProcessBrokerClient(root, endpoint=cached_ep, auto_launch=False)
    endpoint = client.peek_endpoint(allow_draining=True)
    if endpoint is None:
        return "unknown" if client.broker_host_lock_or_pid_active() else "dead"
    try:
        info = client.inspect(process_id=process_id)
    except (OSError, BrokerError):
        return "unknown"
    if info is None:
        return "dead"
    if (
        info.get("process_id") != process_id
        or type(info.get("alive")) is not bool
        or type(info.get("close_failed")) is not bool
        or type(info.get("exited")) is not bool
    ):
        return "unknown"
    if (info["alive"] and info["exited"]) or (info["alive"] and info["close_failed"]):
        return "unknown"
    if info["alive"] or info["close_failed"]:
        return "alive"
    if info["exited"]:
        return "dead"
    return "unknown"


def broker_process_alive(process_id: str) -> bool:
    return inspect_broker_process_liveness(process_id) == "alive"


def broker_proc_is_busy(proc: dict[str, Any]) -> bool:
    return _broker_proc_is_busy(proc)


def close_broker_process_if_idle(
    process_id: str,
    expected_generation: int,
    *,
    require_unattached: bool = True,
) -> bool:
    broker = peek_running_process_broker()
    if broker is None:
        return False
    return broker.close_process(
        process_id=process_id,
        writer_generation=expected_generation,
        force_admin=True,
        require_idle=True,
        require_unattached=require_unattached,
    )


def close_broker_processes_under(directory: Path) -> int:
    broker = peek_running_process_broker(allow_draining=True)
    if broker is None:
        return 0
    root = Path(directory).resolve()
    sessions_root = root / "sessions"
    closed = 0
    for proc in broker.list_processes():
        path = broker_node_directory(proc)
        if path is not None and (path == root or path.is_relative_to(sessions_root)):
            if broker.close_process(process_id=str(proc["process_id"]), force_admin=True):
                closed += 1
    return closed


def close_broker_processes_for_installation(installation: str) -> list[str]:
    broker = peek_running_process_broker(allow_draining=True)
    if broker is None:
        return []
    return broker.close_matching_installation(installation)


def select_sibling_eviction_victim(
    directory: Path,
    *,
    local_siblings: list[tuple[Path, Any]],
    skipped_broker_ids: set[str],
    max_sessions: int,
) -> tuple[Path | None, tuple[Path, str, int, bool] | None]:
    """Compute real live sibling count across local+Broker and choose one idle eviction victim.

    Returns (victim_local_path, victim_broker_tuple) where victim_broker_tuple is
    (node_dir, process_id, writer_generation, require_unattached).
    Residual stopped local entries never bypass Broker busy protection.
    """
    sessions_root = directory.parent
    broker_by_path: dict[Path, dict[str, Any]] = {}
    for proc in list_alive_broker_processes():
        bpath = broker_node_directory(proc)
        if bpath is not None and bpath.parent == sessions_root and bpath != directory:
            broker_by_path[bpath] = proc

    active_local_paths: set[Path] = set()
    live_sibling_count = 0
    oldest_time: float | None = None
    victim_local: Path | None = None
    victim_broker: tuple[Path, str, int, bool] | None = None

    for path, entry in local_siblings:
        broker_proc = broker_by_path.get(path)
        with entry.guard:
            state = entry.state
            stopping = entry.stopping
            used_at = entry.last_used_at
        local_alive = state != "stopped" or entry.adapter.is_alive()
        if not local_alive:
            continue
        if broker_proc is not None:
            client = getattr(entry.adapter, "client", None)
            proc_id = str(broker_proc["process_id"])
            broker_gen = int(broker_proc.get("writer_generation") or 0)
            owns_broker = (
                client is not None
                and getattr(client, "is_broker_backed", False)
                and str(getattr(client, "broker_process_id", "")) == proc_id
                and not getattr(client, "broker_superseded", False)
                and not getattr(client, "broker_stream_lost", False)
                and client.is_alive()
                and int(getattr(client, "writer_generation", 0) or 0) == broker_gen
            )
            if not owns_broker:
                # Outdated/superseded/disconnected local entry does NOT own this Broker process;
                # let the remote Broker pass enforce require_unattached=True.
                continue
            active_local_paths.add(path)
            live_sibling_count += 1
            if stopping or state in {"running", "starting", "stopping"}:
                continue
            if proc_id in skipped_broker_ids or _broker_proc_is_busy(broker_proc):
                continue
            own_gen = int(client.writer_generation)
            eff_used = max(used_at, float(broker_proc.get("last_used_at") or broker_proc.get("created_at") or 0.0))
            if oldest_time is None or eff_used < oldest_time:
                oldest_time = eff_used
                victim_local, victim_broker = None, (path, proc_id, own_gen, False)
        else:
            active_local_paths.add(path)
            live_sibling_count += 1
            if stopping or state in {"running", "starting", "stopping"}:
                continue
            if oldest_time is None or used_at < oldest_time:
                oldest_time = used_at
                victim_local, victim_broker = path, None

    for bpath, broker_proc in broker_by_path.items():
        if bpath in active_local_paths:
            continue
        live_sibling_count += 1
        proc_id = str(broker_proc["process_id"])
        if proc_id in skipped_broker_ids or _broker_proc_is_busy(broker_proc):
            continue
        gen = int(broker_proc.get("writer_generation") or 1)
        used_at = float(broker_proc.get("last_used_at") or broker_proc.get("created_at") or 0.0)
        if oldest_time is None or used_at < oldest_time:
            oldest_time = used_at
            victim_local, victim_broker = None, (bpath, proc_id, gen, True)

    if live_sibling_count + 1 <= max_sessions:
        return None, None
    return victim_local, victim_broker


def unattached_broker_siblings(
    directory: Path,
    *,
    tracked_paths: set[Path],
) -> tuple[int, list[tuple[Path, str, int, float]]]:
    """Return (total_unattached_sibling_count, evictable_idle_siblings).

    Each evictable item is (node_directory, process_id, writer_generation, last_used_at).
    Busy/inflight unattached Broker siblings count toward the concurrency cap but are NEVER evicted.
    """
    if directory.parent.name != "sessions":
        return 0, []
    sessions_root = directory.parent
    total = 0
    evictable: list[tuple[Path, str, int, float]] = []
    for proc in list_alive_broker_processes():
        path = broker_node_directory(proc)
        if path is None or path == directory or path in tracked_paths:
            continue
        if path.parent != sessions_root:
            continue
        total += 1
        if _broker_proc_is_busy(proc):
            continue
        used_at = float(proc.get("last_used_at") or proc.get("created_at") or 0.0)
        gen = int(proc.get("writer_generation") or 1)
        evictable.append((path, str(proc["process_id"]), gen, used_at))
    return total, evictable
