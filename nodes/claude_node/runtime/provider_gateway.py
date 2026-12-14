from __future__ import annotations

import logging
import secrets
import threading
import urllib.parse
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import ThreadingHTTPServer
from typing import Any, Iterator

from src.cli_provider_runtime.provider_adapter import provider_protocol
from src.config_loader import ConfigLoader
from src.provider_models import resolve_provider_model
from src.peer_network.egress_origin import capture_egress_origin


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ClaudeGatewayLease:
    token: str
    provider_id: str
    base_url: str


class ClaudeProviderGateway:
    _instance: "ClaudeProviderGateway | None" = None
    _instance_lock = threading.Lock()

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._models: dict[str, str] = {}
        self._leases: dict[str, str] = {}
        self._egress_origins: dict[str, tuple[object | None, str]] = {}
        self._cancellations: dict[str, threading.Event] = {}
        self._reasoning_efforts: dict[str, str] = {}
        self._request_indices: dict[str, int] = {}
        self._request_observers: dict[str, Callable[[dict[str, Any]], None]] = {}
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler_type())
        self._server.daemon_threads = True
        self._server.gateway = self  # type: ignore[attr-defined]
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="claude-provider-gateway",
            daemon=True,
        )
        self._thread.start()

    @classmethod
    def instance(cls) -> "ClaudeProviderGateway":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def register(
        self,
        provider_id: str,
        *,
        reasoning_effort: str = "",
        model: str = "",
    ) -> ClaudeGatewayLease:
        safe_provider_id = str(provider_id or "").strip()
        if not safe_provider_id:
            raise ValueError("provider_id is required")
        config = ConfigLoader().get_provider_config(safe_provider_id)
        modes = config.get("supportmode")
        if not isinstance(modes, list) or not any(
            str(mode).strip() == "chat" for mode in modes
        ):
            raise ValueError(f"Provider {safe_provider_id!r} does not declare chat support.")
        provider_protocol(config)
        normalized_effort = str(reasoning_effort or "").strip()
        if normalized_effort not in {"", "low", "medium", "high", "xhigh", "max"}:
            raise ValueError(f"Unsupported Claude reasoning effort: {normalized_effort!r}.")
        selected_model = resolve_provider_model(config, model)
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._models[token] = selected_model
            self._leases[token] = safe_provider_id
            self._egress_origins[token] = capture_egress_origin()
            self._cancellations[token] = threading.Event()
            self._reasoning_efforts[token] = normalized_effort
            self._request_indices[token] = 0
        host, port = self._server.server_address
        return ClaudeGatewayLease(
            token=token,
            provider_id=safe_provider_id,
            base_url=f"http://{host}:{port}/{urllib.parse.quote(token, safe='')}",
        )

    def release(self, token: str) -> None:
        with self._lock:
            value = str(token or "")
            self._leases.pop(value, None)
            self._egress_origins.pop(value, None)
            cancellation = self._cancellations.pop(value, None)
            if cancellation is not None:
                cancellation.set()
            self._models.pop(value, None)
            self._reasoning_efforts.pop(value, None)
            self._request_indices.pop(value, None)
            self._request_observers.pop(value, None)

    @contextmanager
    def observe_requests(
        self,
        token: str,
        observer: Callable[[dict[str, Any]], None] | None,
    ) -> Iterator[None]:
        normalized = str(token or "")
        if not callable(observer):
            yield
            return
        with self._lock:
            if normalized not in self._leases:
                raise KeyError("Unknown or expired Claude Provider gateway token.")
            if normalized in self._request_observers:
                raise RuntimeError("Claude Provider gateway lease already has an active request observer.")
            self._request_observers[normalized] = observer
        try:
            yield
        finally:
            with self._lock:
                if self._request_observers.get(normalized) is observer:
                    self._request_observers.pop(normalized, None)

    def provider_for_token(self, token: str) -> str:
        with self._lock:
            provider_id = self._leases.get(token)
        if not provider_id:
            raise KeyError("Unknown or expired Claude Provider gateway token.")
        return provider_id

    def cancellation_for_token(self, token: str) -> threading.Event:
        with self._lock:
            return self._cancellations[token]

    def reasoning_effort_for_token(self, token: str) -> str:
        with self._lock:
            if token not in self._leases:
                raise KeyError("Unknown or expired Claude Provider gateway token.")
            return self._reasoning_efforts.get(token, "")

    def egress_origin_for_token(self, token: str) -> tuple[object | None, str]:
        with self._lock:
            return self._egress_origins[token]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)
        with self._lock:
            self._leases.clear()
            self._egress_origins.clear()
            for cancellation in self._cancellations.values():
                cancellation.set()
            self._cancellations.clear()
            self._models.clear()
            self._reasoning_efforts.clear()
            self._request_indices.clear()
            self._request_observers.clear()

    def _observe(
        self,
        token: str,
        *,
        provider_id: str,
        protocol: str,
        requested_model: str,
        provider_model: str,
        reasoning_effort: str,
        payload: dict[str, Any],
    ) -> None:
        with self._lock:
            index = self._request_indices.get(token, 0) + 1
            self._request_indices[token] = index
            observer = self._request_observers.get(token)
        if not callable(observer):
            return
        tools = payload.get("tools")
        observation = {
            "request_index": index,
            "request_api": "claude_messages",
            "provider_id": provider_id,
            "provider_protocol": protocol,
            "requested_model": requested_model,
            "provider_model": provider_model,
            "reasoning_effort": reasoning_effort,
            "stream": bool(payload.get("stream")),
            "message_count": len(payload.get("messages")) if isinstance(payload.get("messages"), list) else 0,
            "tool_count": len(tools) if isinstance(tools, list) else 0,
        }
        try:
            observer(observation)
        except Exception:
            logger.exception("Claude Provider gateway request observer failed")

    def _handler_type(self):
        from .provider_gateway_http import ClaudeGatewayHandler
        return ClaudeGatewayHandler


__all__ = ["ClaudeGatewayLease", "ClaudeProviderGateway"]
