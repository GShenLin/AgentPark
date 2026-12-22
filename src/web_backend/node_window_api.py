"""Launch a local node view and acknowledge renderer readiness, not just process creation."""
from __future__ import annotations

import json
import os
import subprocess
import time
import uuid
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

from src.desktop_host import (
    DESKTOP_HOST_SETUP_HINT,
    desktop_host_env,
    desktop_host_executable,
)
from src.workspace_settings import get_workspace_root
from .request_access import is_local_request
from .node_window_alerts import NodeWindowAlerts
from .interaction_windows import InteractionWindows
from src.user_interaction_store import read_interaction_request


PresenceId = Annotated[str, StringConstraints(strict=True, pattern=r'\S')]


class FocusTarget(BaseModel):
    model_config = ConfigDict(extra='forbid')
    graph_id: PresenceId
    node_id: PresenceId


class FocusState(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target: FocusTarget | None


class NodeWindowApi:
    def __init__(self, core: object):
        self.core = core
        self.alerts = NodeWindowAlerts(core.graph_events, self.open_local)
        self.interactions = InteractionWindows(core.graph_events, self.open_interaction)

    @staticmethod
    def _require_local(request: Request | WebSocket) -> int:
        if not is_local_request(request) or getattr(request.state, "peer_principal", None) is not None:
            raise HTTPException(403, "智能体悬浮窗只能在 AgentPark 所在电脑打开。")
        port = request.scope["server"][1]
        origin = request.headers.get("origin")
        if origin:
            try:
                parsed = urlsplit(origin)
                allowed = parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"} and parsed.port == port
            except ValueError:
                allowed = False
            if not allowed:
                raise HTTPException(403, "Desktop launch requires the local AgentPark origin.")
        if request.headers.get("sec-fetch-site") == "cross-site":
            raise HTTPException(403, "Cross-site desktop launch is not allowed.")
        return port

    def status(self, request: Request) -> dict:
        self._require_local(request)
        return self.alerts.status()

    async def focus(self, websocket: WebSocket) -> None:
        try:
            self._require_local(websocket)
        except HTTPException:
            await websocket.close(code=1008)
            return
        connection_id = uuid.uuid4().hex
        await websocket.accept()
        try:
            while True:
                state = FocusState.model_validate(await websocket.receive_json())
                target = state.target
                self.alerts.set_viewing(connection_id, (target.graph_id, target.node_id) if target else None)
                await websocket.send_json(state.model_dump())
        except WebSocketDisconnect:
            pass  # Closing the browser releases foreground presence in finally.
        except (ValidationError, json.JSONDecodeError):
            await websocket.close(code=1008)
        finally:
            self.alerts.set_viewing(connection_id, None)

    def open(self, node_id: str, request: Request, graph_id: str = "") -> dict:
        return self.open_local(node_id, graph_id, self._require_local(request))

    def open_local(self, node_id: str, graph_id: str, port: int, session_id: str = "") -> dict:
        graph, node, _, _ = self.core.node_ops._resolve_node_instance_folder(node_id, graph_id)
        return self._launch(graph, node, port, session_id=session_id)

    def open_interaction(self, request_id: str, port: int) -> dict:
        interaction = read_interaction_request(request_id)
        if interaction["status"] != "pending":
            return {"ok": True, "status": interaction["status"]}
        agent = interaction["agent"]
        return self._launch(agent["graph_id"] or self.core.default_graph_id, agent["node_id"], port, request_id=request_id)

    def _launch(self, graph: str, node: str, port: int, *, request_id: str = "", session_id: str = "") -> dict:
        arguments = [f"--graph={graph}", f"--node={node}"]
        if session_id:
            arguments.append(f"--session={session_id}")
        if request_id:
            arguments.append(f"--interaction={request_id}")
        launch_desktop_window(port, arguments)
        return {"ok": True, "graph_id": graph, "node_id": node}


def launch_desktop_window(port: int, arguments: list[str]) -> None:
    if os.name != "nt":
        raise HTTPException(501, "当前桌面窗口宿主支持 Windows。")
    root = Path(get_workspace_root())
    executable = desktop_host_executable(root)
    if not executable.is_file():
        raise HTTPException(503, f"桌面窗口运行环境尚未安装，请运行 {DESKTOP_HOST_SETUP_HINT}。")
    receipts = root / ".runtime" / "node-windows"
    receipts.mkdir(parents=True, exist_ok=True)
    receipt_id = uuid.uuid4().hex
    receipt = receipts / f"{receipt_id}.json"
    env = desktop_host_env(root)
    try:
        with (receipts / "host.log").open("ab") as log:
            subprocess.Popen(
                [str(executable), f"--origin=http://127.0.0.1:{port}",
                 f"--receipt={receipt_id}", *arguments],
                cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS,
                close_fds=True,
            )
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if receipt.exists():
                result = json.loads(receipt.read_text(encoding="utf-8"))
                if result.get("ok") is not True:
                    raise HTTPException(502, str(result.get("error") or "桌面窗口未能加载。"))
                return
            time.sleep(0.1)
        raise HTTPException(504, "桌面窗口未在 25 秒内就绪，请查看 .runtime/node-windows/host.log。")
    except OSError as exc:
        raise HTTPException(500, f"启动桌面窗口失败：{exc}") from exc
    finally:
        receipt.unlink(missing_ok=True)
