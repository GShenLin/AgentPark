"""Embedded Android Python backend host for standalone AgentPark mobile devices.

Runs the full AgentPark FastAPI + Agent + PeerNetwork + DeviceChat backend inside
Android's Foreground Service process via Chaquopy.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
from typing import Callable

import uvicorn

from src.android_http_adapter import AndroidHttpAdapter
from src.android_rtc_adapter import AndroidRtcBackend
from src.peer_network.rtc_backend import register_rtc_backend
from src.providers.curl_transport import CurlHttpTransport

LOGGER = logging.getLogger(__name__)
DEFAULT_ANDROID_PORT = 8766
STARTUP_TIMEOUT_SECONDS = 30.0
SEED_FILES = (
    "SOUL.md",
    "IDENTITY.md",
    "config/modelProvider.README.md",
)


class _EmbeddedUvicornServer(uvicorn.Server):
    """Uvicorn server safe to run on a non-main thread inside Android Service."""

    def install_signal_handlers(self) -> None:
        return None


def prepare_android_workspace(
    workspace_root: Path,
    resource_root: Path,
    *,
    default_port: int = DEFAULT_ANDROID_PORT,
) -> None:
    """Create persistent writable workspace directories and seed immutable defaults."""
    for rel in ("config", ".auth", ".cache", ".runtime", "logs", "memories", "data"):
        (workspace_root / rel).mkdir(parents=True, exist_ok=True)

    for rel in SEED_FILES:
        source = resource_root / rel
        target = workspace_root / rel
        if source.is_file() and not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)

    # The skill loader resolves built-ins and their resources from the writable project.
    # Install complete directories together and preserve existing user-edited skills.
    packaged_skills = resource_root / ".agents" / "skills"
    if packaged_skills.is_dir():
        skills = workspace_root / ".agents" / "skills"
        skills.mkdir(parents=True, exist_ok=True)
        for source in packaged_skills.iterdir():
            target = skills / source.name
            if source.is_dir() and not target.exists():
                with tempfile.TemporaryDirectory(dir=skills) as staging:
                    ready = Path(staging) / source.name
                    shutil.copytree(source, ready)
                    ready.rename(target)

    config_path = workspace_root / "config" / "config.json"
    provider_path = workspace_root / "config" / "modelProvider.json"
    if not provider_path.exists():
        from src.file_transaction import atomic_write_text
        atomic_write_text(str(provider_path), '{"providers": {}}\n')
    if not config_path.is_file():
        default_config = {
            "server": {
                "host": "0.0.0.0",
                "port": int(default_port),
            }
        }
        config_path.write_text(json.dumps(default_config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class AndroidEmbeddedRuntime:
    """Owns the embedded Uvicorn/FastAPI lifecycle inside AgentParkRuntimeService."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._server: _EmbeddedUvicornServer | None = None
        self._facade = None
        self._app = None
        self._port: int = 0
        self._host: str = "0.0.0.0"
        self._device_name: str = ""
        self._started_event = threading.Event()
        self._startup_error: str = ""
        self._restart_callback: Callable[[], None] | None = None

    def start(
        self,
        *,
        workspace_root: str,
        resource_root: str,
        device_name: str = "",
        preferred_port: int = DEFAULT_ANDROID_PORT,
        http_bridge=None,
        rtc_bridge=None,
        restart_callback=None,
    ) -> dict:
        with self._lock:
            if self._thread is not None and self._thread.is_alive() and self._server is not None and self._server.started:
                return self.status()

            workspace = Path(workspace_root).resolve()
            resources = Path(resource_root).resolve()
            prepare_android_workspace(workspace, resources, default_port=int(preferred_port or DEFAULT_ANDROID_PORT))

            os.environ["AGENTPARK_ANDROID_APP"] = "1"
            os.environ["AGENTPARK_WORKSPACE_ROOT"] = str(workspace)
            os.environ["AGENTPARK_RESOURCE_ROOT"] = str(resources)
            os.environ["PYTHONUTF8"] = "1"
            os.environ["PYTHONIOENCODING"] = "utf-8"
            os.environ.setdefault("HOME", str(workspace))
            os.environ.setdefault("TMPDIR", str(workspace / ".runtime"))
            if device_name and str(device_name).strip():
                os.environ["AGENTPARK_DEVICE_NAME"] = str(device_name).strip()[:100]
            self._device_name = os.environ.get("AGENTPARK_DEVICE_NAME", "AgentPark Mobile")
            self._restart_callback = restart_callback

            if http_bridge is not None:
                CurlHttpTransport.register_platform_backend(AndroidHttpAdapter(http_bridge))
            if rtc_bridge is not None:
                register_rtc_backend(AndroidRtcBackend(rtc_bridge))

            from src.memory_root import configure_memories_root
            from src.project_process_environment import apply_project_process_environment
            from src.runtime_environment import initialize_runtime_environment
            from src.runtime_supervision import runtime_supervisor
            from src.web_backend.facade import WebBackendFacade
            from src.workspace_settings import find_available_server_port, read_server_settings

            apply_project_process_environment()
            initialize_runtime_environment()
            configure_memories_root(str(workspace / "memories"))

            server_settings = read_server_settings()
            host = str(server_settings.get("host") or "0.0.0.0").strip() or "0.0.0.0"
            desired_port = int(server_settings.get("port") or preferred_port or DEFAULT_ANDROID_PORT)
            port = find_available_server_port(host, desired_port)
            self._host = host
            self._port = port
            self._startup_error = ""
            self._started_event.clear()

            facade = WebBackendFacade(server_port=port)
            app = facade.build()
            self._wire_exit_handlers(app)
            self._facade = facade
            self._app = app

            config = uvicorn.Config(
                app,
                host=host,
                port=port,
                reload=False,
                workers=1,
                loop="asyncio",
                http="h11",
                ws="websockets-sansio",
                log_level="warning",
            )
            server = _EmbeddedUvicornServer(config)
            self._server = server

            runtime_supervisor.configure_listener(host, port)
            runtime_supervisor.start()

            def _serve() -> None:
                try:
                    server.run()
                except BaseException as exc:
                    LOGGER.exception("Embedded Android AgentPark server exited with error")
                    self._startup_error = f"{type(exc).__name__}: {exc}"
                finally:
                    self._started_event.set()

            def _wait_ready() -> None:
                deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
                while time.monotonic() < deadline:
                    if server.started or self._startup_error or (self._thread is not None and not self._thread.is_alive()):
                        self._started_event.set()
                        return
                    time.sleep(0.05)
                self._started_event.set()

            self._thread = threading.Thread(target=_serve, name="agentpark-android-server", daemon=True)
            self._thread.start()
            threading.Thread(target=_wait_ready, name="agentpark-android-ready", daemon=True).start()

        self._started_event.wait(timeout=STARTUP_TIMEOUT_SECONDS + 1.0)
        with self._lock:
            if self._startup_error:
                raise RuntimeError(f"本机 AgentPark 后端启动失败：{self._startup_error}")
            if self._server is None or not self._server.started:
                raise TimeoutError("本机 AgentPark 后端启动超时。")
            return self.status()

    def _wire_exit_handlers(self, app) -> None:
        def _request_exit(reason: str = "android runtime restart") -> None:
            LOGGER.info("Embedded Android runtime exit requested: %s", reason)
            server = self._server
            if server is not None:
                server.should_exit = True
            callback = self._restart_callback
            if callback is not None:
                try:
                    callback()
                except Exception:
                    LOGGER.exception("Android restart callback failed")

        app.state.request_server_exit = _request_exit
        app.state.request_workspace_exit = _request_exit

    def stop(self) -> dict:
        with self._lock:
            server = self._server
            thread = self._thread
            if server is not None:
                server.should_exit = True
        if thread is not None and thread.is_alive():
            thread.join(timeout=10.0)
        with self._lock:
            self._server = None
            self._thread = None
            self._facade = None
            self._app = None
            self._port = 0
            return self.status()

    def status(self) -> dict:
        with self._lock:
            running = bool(
                self._thread is not None
                and self._thread.is_alive()
                and self._server is not None
                and self._server.started
            )
            port = self._port if running else 0
            peer_id = ""
            enrollment_state = "disconnected"
            coordinator_connected = False
            device_name = self._device_name
            if running and self._facade is not None:
                service = getattr(getattr(self._facade.core, "peer_api", None), "started_service", None)
                if service is not None:
                    peer_id = str(service.identity.peer_id)
                    enrollment_state = str(service.enrollment_state)
                    coordinator_connected = bool(service.coordinator_connected)
                    device_name = str(service.store.settings.display_name)
            return {
                "running": running,
                "host": self._host,
                "port": port,
                "base_url": f"http://127.0.0.1:{port}/" if port else "",
                "peer_id": peer_id,
                "device_name": device_name,
                "enrollment_state": enrollment_state,
                "coordinator_connected": coordinator_connected,
                "error": self._startup_error,
            }


_RUNTIME = AndroidEmbeddedRuntime()


async def _phone_binding_code(service, server_ip: str) -> str:
    from src.peer_network.contracts import DeviceSetup
    from src.peer_network.portal_sign_in import issue_binding_code

    normalized = DeviceSetup(server_ip=server_ip).server_ip
    settings = service.store.settings
    if settings.server_ip and settings.server_ip != normalized:
        raise ValueError("手机节点与登录账号使用的设备服务器不同。")
    if not settings.server_ip:
        settings = DeviceSetup(enabled=True, server_ip=normalized, display_name=settings.display_name).connection_settings()
        await service.configure(settings)
    elif not settings.enabled or not settings.portal_board:
        await service.configure(settings.model_copy(update={"enabled": True, "portal_board": True}))
    async with asyncio.timeout(20):
        while not (service.coordinator_connected and service.enrollment_state == "approved"
                   and service.coordinator_public_key):
            await asyncio.sleep(0.25)
    return issue_binding_code(service.identity, service.coordinator_public_key)


def phone_binding_code(server_ip: str) -> str:
    """Native portal bridge. Sign on the peer service's owning event loop."""
    with _RUNTIME._lock:
        service = _RUNTIME._facade.core.peer_api.started_service if _RUNTIME._facade else None
        if service is None or not service.event_loop or not service.event_loop.is_running():
            raise RuntimeError("手机节点尚未就绪。")
        future = asyncio.run_coroutine_threadsafe(_phone_binding_code(service, server_ip), service.event_loop)
    try:
        return future.result(timeout=25)
    except TimeoutError as exc:
        future.cancel()
        raise TimeoutError("手机节点连接设备服务器超时。") from exc


def start_runtime(
    workspace_root: str,
    resource_root: str,
    device_name: str = "",
    preferred_port: int = DEFAULT_ANDROID_PORT,
    http_bridge=None,
    rtc_bridge=None,
    restart_callback=None,
) -> str:
    """JSON-returning entrypoint convenient for Chaquopy Java callers."""
    result = _RUNTIME.start(
        workspace_root=workspace_root,
        resource_root=resource_root,
        device_name=device_name,
        preferred_port=int(preferred_port),
        http_bridge=http_bridge,
        rtc_bridge=rtc_bridge,
        restart_callback=restart_callback,
    )
    return json.dumps(result, ensure_ascii=False)


def runtime_status() -> str:
    return json.dumps(_RUNTIME.status(), ensure_ascii=False)


def stop_runtime() -> str:
    return json.dumps(_RUNTIME.stop(), ensure_ascii=False)
