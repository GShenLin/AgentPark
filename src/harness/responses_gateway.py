from __future__ import annotations

import json
import logging
import secrets
import threading
import urllib.parse
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from typing import Any, Iterator

from src.cli_provider_runtime.http_transport import UpstreamHttpError, UpstreamTransportError, primed_stream
from src.cli_provider_runtime.gateway_dispatch import dispatch_responses, dispatch_chat_completions
from src.cli_provider_runtime.http_transport import upstream_cancellation_scope
from src.cli_provider_runtime.provider_adapter import provider_protocol
from src.cli_provider_runtime.responses_conversion import stream_failed
from src.config_loader import ConfigLoader
from src.provider_models import resolve_provider_model
from src.peer_network.egress_origin import capture_egress_origin, egress_origin_scope
from src.runtime_cancellation import CancellationRequested

MAX_REQUEST_BYTES = 32 * 1024 * 1024
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GatewayLease:
    token: str
    provider_id: str
    base_url: str


class HarnessResponsesGateway:
    _instance: "HarnessResponsesGateway | None" = None
    _instance_lock = threading.Lock()

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._models: dict[str, str] = {}
        self._reasoning_efforts: dict[str, str] = {}
        self._leases: dict[str, str] = {}
        self._egress_origins: dict[str, tuple[object | None, str]] = {}
        self._cancellations: dict[str, threading.Event] = {}
        self._request_indices: dict[str, int] = {}
        self._request_observers: dict[str, Callable[[dict[str, Any]], None]] = {}
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler_type())
        self._server.daemon_threads = True
        self._server.gateway = self  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._server.serve_forever, name="harness-provider-gateway", daemon=True)
        self._thread.start()

    @classmethod
    def instance(cls) -> "HarnessResponsesGateway":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def register(self, provider_id: str, *, model: str = "", reasoning_effort: str = "") -> GatewayLease:
        safe_provider_id = str(provider_id or "").strip()
        if not safe_provider_id:
            raise ValueError("provider_id is required")
        config = ConfigLoader().get_provider_config(safe_provider_id)
        modes = config.get("supportmode")
        if not isinstance(modes, list) or not any(str(mode).strip() == "chat" for mode in modes):
            raise ValueError(f"Provider {safe_provider_id!r} does not declare chat support.")
        provider_protocol(config)
        selected_model = resolve_provider_model(config, model)
        from .reasoning_config import validate_reasoning_effort
        validate_reasoning_effort(reasoning_effort, {**config, "model": selected_model})
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._models[token] = selected_model
            self._reasoning_efforts[token] = reasoning_effort
            self._leases[token] = safe_provider_id
            self._egress_origins[token] = capture_egress_origin()
            self._cancellations[token] = threading.Event()
            self._request_indices[token] = 0
        host, port = self._server.server_address
        return GatewayLease(
            token=token,
            provider_id=safe_provider_id,
            base_url=f"http://{host}:{port}/v1/{urllib.parse.quote(token, safe='')}",
        )

    def update_model(self, token: str, model: str, *, reasoning_effort: str | None = None) -> None:
        normalized_token = str(token or "")
        with self._lock:
            provider_id = self._leases.get(normalized_token)
            if not provider_id:
                raise KeyError("Unknown or expired Harness Provider gateway token.")
            config = ConfigLoader().get_provider_config(provider_id)
            self._models[normalized_token] = resolve_provider_model(config, model)
            if reasoning_effort is not None:
                self._reasoning_efforts[normalized_token] = str(reasoning_effort)

    def release(self, token: str) -> None:
        with self._lock:
            t = str(token or "")
            if (cancellation := self._cancellations.pop(t, None)) is not None:
                cancellation.set()
            for bucket in (self._leases, self._egress_origins, self._models, self._reasoning_efforts, self._request_indices, self._request_observers):
                bucket.pop(t, None)

    @contextmanager
    def observe_requests(
        self,
        token: str,
        observer: Callable[[dict[str, Any]], None] | None,
    ) -> Iterator[None]:
        normalized_token = str(token or "")
        if not callable(observer):
            yield
            return
        with self._lock:
            if normalized_token not in self._leases:
                raise KeyError("Unknown or expired Harness Provider gateway token.")
            if normalized_token in self._request_observers:
                raise RuntimeError("Harness Provider gateway lease already has an active request observer.")
            self._request_observers[normalized_token] = observer
        try:
            yield
        finally:
            with self._lock:
                if self._request_observers.get(normalized_token) is observer:
                    self._request_observers.pop(normalized_token, None)

    def provider_for_token(self, token: str) -> str:
        with self._lock:
            provider_id = self._leases.get(token)
        if not provider_id:
            raise KeyError("Unknown or expired Harness Provider gateway token.")
        return provider_id

    def cancellation_for_token(self, token: str) -> threading.Event:
        with self._lock:
            return self._cancellations[token]

    def egress_origin_for_token(self, token: str) -> tuple[object | None, str]:
        with self._lock:
            return self._egress_origins[token]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)
        with self._lock:
            for cancellation in self._cancellations.values():
                cancellation.set()
            self._cancellations.clear()
            self._leases.clear()
            self._egress_origins.clear()
            self._models.clear()
            self._reasoning_efforts.clear()
            self._request_indices.clear()
            self._request_observers.clear()

    def _observe_request(
        self,
        token: str,
        *,
        provider_id: str,
        requested_model: str,
        provider_model: str,
        payload: dict[str, Any],
    ) -> None:
        with self._lock:
            request_index = self._request_indices.get(token, 0) + 1
            self._request_indices[token] = request_index
            observer = self._request_observers.get(token)
        if not callable(observer):
            return
        event = {
            "method": "agentpark/providerGateway/request",
            "params": _request_observation(
                request_index=request_index,
                provider_id=provider_id,
                requested_model=requested_model,
                provider_model=provider_model,
                payload=payload,
            ),
        }
        try:
            observer(event)
        except Exception:
            logger.exception("Harness Provider gateway request observer failed")

    def _handler_type(self):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version = "AgentParkHarnessGateway/1"

            def do_POST(self) -> None:
                self.close_connection = True
                self._response_started = False
                self._streaming = False
                self._stream_response_id = ""
                try:
                    token = self._route_token()
                    provider_id = self.server.gateway.provider_for_token(token)  # type: ignore[attr-defined]
                    payload = self._read_payload()
                    with (upstream_cancellation_scope(self.server.gateway.cancellation_for_token(token),
                                                     client_socket=self.connection),
                          egress_origin_scope(*self.server.gateway.egress_origin_for_token(token))):
                        self._dispatch(token, provider_id, payload)
                except CancellationRequested:
                    # The owning process was stopped and its lease cancelled;
                    # there is no client left to receive an error response.
                    logger.debug("Harness Provider request cancelled")
                except KeyError as exc:
                    self._send_error(404, str(exc))
                except UpstreamHttpError as exc:
                    if not self._response_started:
                        self._raw_error(exc.status, exc.body,
                                        exc.headers.get("content-type", "application/json"), exc.retry_headers)
                    else:
                        self._send_error(exc.status, str(exc))
                except UpstreamTransportError as exc:
                    self._send_error(502, str(exc))
                except ValueError as exc:
                    self._send_error(400, str(exc))
                except Exception as exc:
                    self._send_error(500, f"{type(exc).__name__}: {exc}")

            def _send_error(self, status: int, message: str) -> None:
                if not self._response_started:
                    self._json_error(status, message)
                    return
                if self._streaming:
                    response_id = self._stream_response_id or f"resp_agentpark_{uuid.uuid4().hex}"
                    try:
                        if self._chat:
                            body = {"error": {
                                "message": message, "code": status,
                                "type": "server_error" if status >= 500 else "invalid_request_error",
                            }}
                            self.wfile.write(("data: " + json.dumps(body) + "\n\n").encode())
                        else:
                            self.wfile.write(stream_failed(
                                response_id, message, code="server_error" if status >= 500 else str(status)))
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                        return

            def _route_token(self) -> str:
                path = urllib.parse.urlsplit(self.path).path
                parts = [urllib.parse.unquote(part) for part in path.split("/") if part]
                self._chat = parts[2:] in (["chat", "completions"], ["v1", "chat", "completions"])
                if len(parts) < 3 or parts[0] != "v1" or (parts[2:] != ["responses"] and not self._chat):
                    raise ValueError("Harness Provider gateway requires a Responses or Chat Completions endpoint.")
                return parts[1]

            def _read_payload(self) -> dict[str, Any]:
                raw_length = self.headers.get("Content-Length")
                if raw_length is None:
                    raise ValueError("Content-Length is required.")
                try:
                    length = int(raw_length)
                except ValueError as exc:
                    raise ValueError("Content-Length must be an integer.") from exc
                if length < 0 or length > MAX_REQUEST_BYTES:
                    raise ValueError(f"Request body exceeds {MAX_REQUEST_BYTES} bytes.")
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ValueError("Request body must be UTF-8 JSON.") from exc
                if not isinstance(payload, dict):
                    raise ValueError("Request body must be a JSON object.")
                return payload

            def _dispatch(self, token: str, provider_id: str, payload: dict[str, Any]) -> None:
                config = ConfigLoader().get_provider_config(provider_id)
                model = resolve_provider_model(config, self.server.gateway._models[token])
                config["model"] = model
                if not model:
                    raise ValueError(f"Provider {provider_id!r} has no model.")
                requested_model = str(payload.get("model") or "").strip()
                payload = dict(payload)
                payload["model"] = model
                effort = self.server.gateway._reasoning_efforts[token]
                if effort:
                    # The node's explicit Provider setting owns the wire value;
                    # a native runtime may normalize max/off for its own catalog.
                    reasoning = payload.get("reasoning", {})
                    if not isinstance(reasoning, dict):
                        raise ValueError("Harness reasoning must be an object.")
                    if self._chat:
                        payload["reasoning_effort"] = effort
                    else:
                        payload["reasoning"] = {**reasoning, "effort": effort}
                self.server.gateway._observe_request(  # type: ignore[attr-defined]
                    token,
                    provider_id=provider_id,
                    requested_model=requested_model,
                    provider_model=model,
                    payload=payload,
                )
                if self._chat:
                    result = dispatch_chat_completions(config, payload)
                else:
                    client_headers = {key.lower(): value for key, value in self.headers.items()}
                    result = dispatch_responses(config, payload, client_headers=client_headers)
                if result.stream is not None:
                    with primed_stream(result.stream) as chunks:
                        self._streaming = True
                        self._stream_response_id = f"resp_agentpark_{uuid.uuid4().hex}"
                        self._start_stream(result.content_type)
                        for chunk in chunks:
                            self.wfile.write(chunk)
                            self.wfile.flush()
                    return
                if result.json_body is None:
                    raise RuntimeError("Gateway dispatch returned no JSON body.")
                self._json_response(result.status, result.json_body)

            def _start_stream(self, content_type: str = "text/event-stream") -> None:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self._response_started = True

            def _json_response(self, status: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self._response_started = True
                self.wfile.write(body)

            def _json_error(self, status: int, message: str) -> None:
                self._json_response(status, {"error": {
                    "message": str(message),
                    "type": "server_error" if status >= 500 else "invalid_request_error",
                }})

            def _raw_error(self, status: int, body: bytes, content_type: str, headers: dict[str, str]) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self._response_started = True
                self.wfile.write(body)

            def log_message(self, _format: str, *args: object) -> None:
                return

        return Handler


def _request_observation(
    *,
    request_index: int,
    provider_id: str,
    requested_model: str,
    provider_model: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    raw_input = payload.get("input")
    input_item_count = len(raw_input) if isinstance(raw_input, list) else int(bool(raw_input))
    tools = payload.get("tools")
    tools_included_count = len(tools) if isinstance(tools, list) else 0
    if isinstance(raw_input, list):
        tools_included_count += sum(
            len(item.get("tools"))
            for item in raw_input
            if isinstance(item, dict)
            and item.get("type") == "additional_tools"
            and isinstance(item.get("tools"), list)
        )
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return {
        "request_index": request_index,
        "provider_id": provider_id,
        "requested_model": requested_model,
        "provider_model": provider_model,
        "payload_chars": len(encoded),
        "approx_payload_tokens": (len(encoded) + 3) // 4,
        "input_item_count": input_item_count,
        "tools_included_count": tools_included_count,
        "instructions_chars": len(str(payload.get("instructions") or "")),
        "stream": payload.get("stream") is True,
    }


__all__ = ["HarnessResponsesGateway", "GatewayLease"]
