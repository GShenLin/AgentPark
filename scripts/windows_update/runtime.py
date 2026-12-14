"""Identify, stop and verify only the selected portable installation."""
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import time
from urllib.parse import quote

import psutil
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlTransportError

from .manifest import MAIN


def local_host(host):
    if host in ("0.0.0.0", ""):
        return "127.0.0.1"
    if host == "::":
        return "[::1]"
    return f"[{host}]" if ":" in host else host


def api(state, path, method="GET"):
    host = local_host(state["host"])
    response = CurlHttpTransport().request(url=f"http://{host}:{state['port']}{path}", method=method,
        trust_env=False, follow_redirects=False, timeout_sec=5, connect_timeout=2)
    response.raise_for_status()
    return response.json()


def running(root):
    pidfile = root / ".runtime/agentpark-server.pid"
    try:
        state = json.loads(pidfile.read_bytes())
        process = psutil.Process(state["pid"])
        if Path(process.exe()) != root / MAIN:
            return None  # Stale PID, possibly reused by another process.
    except (FileNotFoundError, psutil.NoSuchProcess):
        return None
    if Path(state["workspace_root"]) != root or state["kind"] != "fast_api_server":
        raise ValueError("PID record does not match selected installation")
    # Confirm the listener belongs to this process, including non-loopback binds.
    if not any(c.status == psutil.CONN_LISTEN and c.laddr.port == state["port"] and
               (c.laddr.ip == state["host"] or (state["host"] == "localhost" and ipaddress.ip_address(c.laddr.ip).is_loopback))
               for c in process.net_connections(kind="tcp")):
        raise RuntimeError("Server is starting or its listener changed")
    info = api(state, "/api/system/status")
    if not info["ok"] or info["pid"] != process.pid:
        raise RuntimeError("Listener identity changed")
    return state


def graph_busy(state):
    for graph in api(state, "/api/graphs")["graphs"]:
        status = api(state, "/api/graphs/" + quote(graph["id"], safe="") + "/runner/status")
        if status["running_node_count"] or status["ready_pending_count"]:
            return True
        nodes = api(state, "/api/nodes/instances/configs?view=board&graph_id=" + quote(graph["id"], safe=""))["nodes"]
        if any(node.get("state") == "working" or node.get("inflight_sessions") for node in nodes):
            return True
    return False


def stop(root, *, when_idle=False, cancel=None):
    state = running(root)
    while state and when_idle and graph_busy(state):
        if cancel is None:
            time.sleep(1)
        elif cancel.wait(1):
            raise InterruptedError("已取消等待，服务继续运行")
        state = running(root)
    if cancel is not None and cancel.is_set():
        raise InterruptedError("已取消等待，服务继续运行")
    if state:
        process = psutil.Process(state["pid"])
        parent = process.parent()
        waits = [process]
        if parent and Path(parent.exe()) == root / MAIN:
            waits.append(parent)
        if not api(state, "/api/system/exit", "POST")["ok"]:
            raise RuntimeError("Server refused shutdown")
        _, alive = psutil.wait_procs(waits, timeout=45)
        if alive:
            raise TimeoutError("Waiting for AgentPark to exit")
    return state


def launch(root, listener, expected_version):
    command = [str(root / MAIN), "--no-browser"]
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    if listener:
        env.update(AGENTPARK_RESTART_LISTENER="1", AGENTPARK_SERVER_HOST=listener["host"],
                   AGENTPARK_SERVER_PORT=str(listener["port"]))
        command.extend(["--host", listener["host"], "--port", str(listener["port"])])
    logs = root / ".agentpark-update/startup.log"
    with logs.open("ab", buffering=0) as log:
        child = subprocess.Popen(command, env=env, cwd=root, stdin=subprocess.DEVNULL,
            stdout=log, stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW)
    deadline = time.monotonic() + 120
    try:
        while child.poll() is None and time.monotonic() < deadline:
            try:
                state = running(root)
            except (CurlTransportError, RuntimeError, psutil.NoSuchProcess):
                state = None
            if state and state["parent_pid"] == child.pid:
                if listener and (state["host"], state["port"]) != (listener["host"], listener["port"]):
                    raise RuntimeError("New service changed listener")
                if expected_version is not None and api(state, "/api/system/update")["version"] != expected_version:
                    raise RuntimeError("New server returned the wrong build")
                return state
            time.sleep(.35)
        raise RuntimeError(f"AgentPark did not become ready. See {logs}")
    except BaseException:
        if child.poll() is None:
            # Only processes descended from the bootloader started above.
            children = psutil.Process(child.pid).children(recursive=True)
            for proc in reversed(children):
                try:
                    proc.terminate()
                except psutil.NoSuchProcess:
                    continue
            child.terminate()
            child.wait(15)
            psutil.wait_procs(children, timeout=10)
        raise
