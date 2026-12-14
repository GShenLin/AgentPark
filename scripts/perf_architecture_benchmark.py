"""Repeatable architecture & performance benchmark suite for AgentPark."""
from __future__ import annotations

import ast
import asyncio
import collections
import http.server
import json
import os
import sqlite3
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def bench_architecture() -> dict:
    edges = collections.defaultdict(list)
    reverse_web_backend = 0
    bom_files = []
    big_files = {"src": 0, "functions": 0, "webui/src": 0}

    for base in ("src", "functions"):
        for root, dirs, files in os.walk(ROOT / base):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            rel = os.path.relpath(root, ROOT / "src") if base == "src" else ""
            src_pkg = "(root)" if rel == "." else rel.split(os.sep)[0]
            for f in files:
                if not f.endswith(".py"):
                    continue
                p = Path(root) / f
                raw = p.read_bytes()
                if raw.startswith(b"\xef\xbb\xbf"):
                    bom_files.append(str(p.relative_to(ROOT)))
                lines = raw.decode("utf-8-sig", errors="replace").splitlines()
                if len(lines) > 400:
                    big_files[base] += 1
                if base != "src":
                    continue
                tree = ast.parse("\n".join(lines), filename=str(p))
                for node in ast.walk(tree):
                    mod = None
                    if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("src."):
                        mod = node.module
                    elif isinstance(node, ast.Import):
                        for a in node.names:
                            if a.name.startswith("src."):
                                mod = a.name
                    if not mod:
                        continue
                    parts = mod.split(".")
                    if len(parts) < 2:
                        continue
                    tgt = parts[1] if (ROOT / "src" / parts[1]).is_dir() else "(root)"
                    if tgt == "web_backend" and src_pkg not in ("web_backend", "(root)"):
                        reverse_web_backend += 1
                    if src_pkg != "(root)" and tgt != "(root)" and tgt != src_pkg:
                        edges[(src_pkg, tgt)].append(mod)

    for root, _, files in os.walk(ROOT / "webui" / "src"):
        for f in files:
            if not f.endswith((".ts", ".vue", ".css")):
                continue
            p = Path(root) / f
            raw = p.read_bytes()
            if raw.startswith(b"\xef\xbb\xbf"):
                bom_files.append(str(p.relative_to(ROOT)))
            if len(raw.decode("utf-8-sig", errors="replace").splitlines()) > 400:
                big_files["webui/src"] += 1

    cycles = 0
    seen = set()
    for a, b in edges:
        if (b, a) in edges and (b, a) not in seen:
            seen.add((a, b))
            cycles += 1

    return {
        "subpackage_cycles": cycles,
        "reverse_web_backend_imports": reverse_web_backend,
        "bom_files": len(bom_files),
        "files_over_400_lines": big_files,
    }


def bench_sse_concurrency() -> dict:
    from anyio import to_thread
    from src.web_backend.graph_event_stream import GraphEventStreamStore

    store = GraphEventStreamStore()

    async def run_test() -> dict:
        # Check whether async waiter exists (after Phase 1) vs legacy thread blocking
        has_async = hasattr(store, "wait_for_global_change_async")
        stop = threading.Event()
        active_waiters = 0
        pinned_threads = 0
        lock = threading.Lock()
        initial_threads = threading.active_count()

        if has_async:
            async def sse_client(idx: int) -> None:
                nonlocal active_waiters
                v = store.get_global_version()
                with lock:
                    active_waiters += 1
                try:
                    while not stop.is_set():
                        ev = await store.wait_for_global_change_async(v, timeout=0.25)
                        if ev is not None:
                            v = int(ev.get("global_version") or v)
                finally:
                    with lock:
                        active_waiters -= 1

            tasks = [asyncio.create_task(sse_client(i)) for i in range(45)]
            await asyncio.sleep(0.05)
            pinned_threads = max(0, threading.active_count() - initial_threads)

            # Measure sync-handler responsiveness via anyio.to_thread while 45 SSE clients are open
            t0 = time.perf_counter()
            await asyncio.gather(*(to_thread.run_sync(lambda: 1 + 1) for _ in range(20)))
            sync_probe_ms = (time.perf_counter() - t0) * 1000

            # Measure publish throughput across 45 open waiters
            t1 = time.perf_counter()
            for i in range(500):
                store.publish("g1", {"event": "node_live", "seq": i})
            publish_ms = (time.perf_counter() - t1) * 1000

            stop.set()
            await asyncio.gather(*tasks)
        else:
            # Legacy behavior: 45 open SSE clients occupy AnyIO worker threads (default limit = 40!)
            def legacy_wait(v: int) -> dict | None:
                return store.wait_for_global_change(v, timeout=0.35)

            async def sse_client_legacy() -> None:
                v = store.get_global_version()
                while not stop.is_set():
                    ev = await to_thread.run_sync(legacy_wait, v)
                    if ev is not None:
                        v = int(ev.get("global_version") or v)

            tasks = [asyncio.create_task(sse_client_legacy()) for _ in range(45)]
            await asyncio.sleep(0.08)
            pinned_threads = max(0, threading.active_count() - initial_threads)

            t0 = time.perf_counter()
            await asyncio.gather(*(to_thread.run_sync(lambda: 1 + 1) for _ in range(20)))
            sync_probe_ms = (time.perf_counter() - t0) * 1000

            t1 = time.perf_counter()
            for i in range(500):
                store.publish("g1", {"event": "node_live", "seq": i})
            publish_ms = (time.perf_counter() - t1) * 1000

            stop.set()
            await asyncio.gather(*tasks)

        return {
            "mode": "async_queue" if has_async else "sync_threadpool",
            "open_sse_clients": 45,
            "pinned_os_threads": pinned_threads,
            "concurrent_20_sync_ops_ms": round(sync_probe_ms, 2),
            "publish_500_events_ms": round(publish_ms, 2),
        }

    return asyncio.run(run_test())


def bench_workspace_accounts_and_sqlite() -> dict:
    import src.workspace_accounts as wa_mod
    from src.web_backend.turn_audit_index import TurnAuditIndex, AuditSources

    with tempfile.TemporaryDirectory() as tmp:
        orig_get_root = wa_mod.get_workspace_root
        wa_mod.get_workspace_root = lambda: tmp
        try:
            accounts = wa_mod.WorkspaceAccounts()
            accounts.create("owner", "owner-password-123", True)
            token = accounts.login("owner", "owner-password-123", "", local=True)
            assert token is not None

            t0 = time.perf_counter()
            for _ in range(500):
                assert accounts.enabled() is True
            enabled_ms = (time.perf_counter() - t0) * 1000

            t1 = time.perf_counter()
            for _ in range(500):
                acc = accounts.authenticate(token, local=True)
                assert acc is not None
            auth_ms = (time.perf_counter() - t1) * 1000
        finally:
            wa_mod.get_workspace_root = orig_get_root

        # SQLite multi-thread read/write contention on TurnAuditIndex
        import src.web_backend.turn_audit_index as tai_mod
        orig_cache_dir = tai_mod.get_workspace_cache_dir
        tai_mod.get_workspace_cache_dir = lambda: tmp
        errors = []
        try:
            with TurnAuditIndex(tmp) as idx:
                idx.store("rt", AuditSources(), [{"trace_id": "t0"}])

                def writer(wid: int) -> None:
                    for i in range(60):
                        try:
                            idx.store(f"rt-{wid}", AuditSources(), [{"trace_id": f"{wid}-{i}"}])
                        except sqlite3.OperationalError as exc:
                            errors.append(str(exc))

                def reader(rid: int) -> None:
                    for i in range(100):
                        try:
                            idx.load(f"rt-{i % 2}")
                        except sqlite3.OperationalError as exc:
                            errors.append(str(exc))

                threads = [threading.Thread(target=writer, args=(w,)) for w in range(2)] + [
                    threading.Thread(target=reader, args=(r,)) for r in range(4)
                ]
                t2 = time.perf_counter()
                for th in threads:
                    th.start()
                for th in threads:
                    th.join()
                sqlite_contention_ms = (time.perf_counter() - t2) * 1000
        finally:
            tai_mod.get_workspace_cache_dir = orig_cache_dir

    return {
        "enabled_500_calls_ms": round(enabled_ms, 2),
        "authenticate_500_calls_ms": round(auth_ms, 2),
        "sqlite_contention_ms": round(sqlite_contention_ms, 2),
        "sqlite_lock_errors": len(errors),
    }


def bench_service_host() -> dict:
    from src.service_host import HostBoundService, ServiceHost

    class Sub(HostBoundService):
        own_val = 42

        def own_method(self) -> int:
            return self.own_val

    class Host(ServiceHost):
        def __init__(self) -> None:
            self.host_attr = 7
            self.sub = Sub(self)

        def _iter_service_targets(self) -> tuple[object, ...]:
            return (self.sub,)

    host = Host()
    sub = host.sub

    t0 = time.perf_counter()
    s = 0
    for _ in range(300_000):
        s += sub.own_val
    own_ms = (time.perf_counter() - t0) * 1000

    t1 = time.perf_counter()
    for _ in range(300_000):
        s += sub.host_attr
    host_attr_ms = (time.perf_counter() - t1) * 1000

    t2 = time.perf_counter()
    for _ in range(200_000):
        s += host.own_val
    forward_ms = (time.perf_counter() - t2) * 1000

    return {
        "own_attr_300k_ms": round(own_ms, 2),
        "host_attr_300k_ms": round(host_attr_ms, 2),
        "forward_attr_200k_ms": round(forward_ms, 2),
        "_checksum": s,
    }


def bench_memory_and_config_io() -> dict:
    try:
        from src.node_storage.node_memory_store import append_node_memory_entry
        from src.node_storage.node_config_store import NodeConfigStore
    except ImportError:
        from src.node_storage.node_memory_store import append_node_memory_entry
        from src.node_storage.node_config_store import NodeConfigStore

    with tempfile.TemporaryDirectory() as tmp:
        mem_md = os.path.join(tmp, "memory.md")
        msg_jsonl = os.path.join(tmp, "messages.jsonl")
        t0 = time.perf_counter()
        for i in range(100):
            append_node_memory_entry(mem_md, msg_jsonl, "assistant", f"message {i}")
        append_100_ms = (time.perf_counter() - t0) * 1000

        cfg_path = os.path.join(tmp, "config.json")
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump({"node_id": "n1", "type_id": "agent_node", "state": "idle"}, f)
        store = NodeConfigStore()
        t1 = time.perf_counter()
        for i in range(300):
            store.update_state(cfg_path, "working" if i % 2 == 0 else "idle")
            store.read(cfg_path)
        config_300_ms = (time.perf_counter() - t1) * 1000

    return {
        "append_100_memory_entries_ms": round(append_100_ms, 2),
        "config_300_state_read_ms": round(config_300_ms, 2),
    }


def bench_curl_transport() -> dict:
    from src.providers.curl_transport import CurlHttpTransport

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            body = b'{"posted":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        transport = CurlHttpTransport()
        url = f"http://127.0.0.1:{port}/ping"
        # warmup
        transport.request(url=url)
        get_times = []
        for _ in range(20):
            t0 = time.perf_counter()
            resp = transport.request(url=url)
            assert resp.status_code == 200
            get_times.append((time.perf_counter() - t0) * 1000)
        post_times = []
        for _ in range(10):
            t0 = time.perf_counter()
            resp = transport.request(
                url=url,
                method="POST",
                headers={"Content-Type": "application/json"},
                body=b'{"hello":"world"}',
            )
            assert resp.status_code == 200
            post_times.append((time.perf_counter() - t0) * 1000)
    finally:
        server.shutdown()
        server.server_close()

    return {
        "get_20_median_ms": round(statistics.median(get_times), 2),
        "get_20_total_ms": round(sum(get_times), 2),
        "post_10_median_ms": round(statistics.median(post_times), 2),
        "post_10_total_ms": round(sum(post_times), 2),
    }


def main() -> None:
    report = {
        "architecture": bench_architecture(),
        "sse": bench_sse_concurrency(),
        "workspace_accounts_sqlite": bench_workspace_accounts_and_sqlite(),
        "service_host": bench_service_host(),
        "memory_config_io": bench_memory_and_config_io(),
        "curl_transport": bench_curl_transport(),
    }
    print(json.dumps(report, indent=2))
    if len(sys.argv) > 1 and sys.argv[1] == "--save":
        Path(sys.argv[2]).write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
