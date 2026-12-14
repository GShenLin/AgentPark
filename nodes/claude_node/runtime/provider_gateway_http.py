from __future__ import annotations

import json
import urllib.parse
from http.server import BaseHTTPRequestHandler
from typing import Any

from src.cli_provider_runtime.http_transport import UpstreamHttpError, UpstreamTransportError, primed_stream
from src.cli_provider_runtime.http_transport import upstream_cancellation_scope
from src.runtime_cancellation import CancellationRequested
from src.cli_provider_runtime.gateway_dispatch import dispatch_messages
from src.cli_provider_runtime.provider_adapter import provider_protocol
from src.config_loader import ConfigLoader
from src.provider_models import resolve_provider_model
from src.peer_network.egress_origin import egress_origin_scope

MAX_REQUEST_BYTES = 32 * 1024 * 1024


class ClaudeGatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "AgentParkClaudeGateway/1"

    def do_POST(self) -> None:
        self.close_connection = True
        self._response_started = False
        try:
            token, endpoint = self._route()
            provider_id = self.server.gateway.provider_for_token(token)  # type: ignore[attr-defined]
            reasoning_effort = self.server.gateway.reasoning_effort_for_token(token)  # type: ignore[attr-defined]
            payload = self._read_payload()
            if endpoint == "count_tokens":
                self._count_tokens(provider_id)
                return
            with (upstream_cancellation_scope(self.server.gateway.cancellation_for_token(token),
                                             client_socket=self.connection),
                  egress_origin_scope(*self.server.gateway.egress_origin_for_token(token))):
                self._messages(token, provider_id, reasoning_effort, payload)
        except CancellationRequested:
            return
        except KeyError as exc:
            self._json_error(404, str(exc))
        except UpstreamHttpError as exc:
            if not self._response_started:
                self._raw_error(
                    exc.status,
                    exc.body,
                    exc.headers.get("content-type", "application/json"),
                    exc.retry_headers,
                )
            else:
                self._stream_error(exc.body.decode("utf-8", errors="replace"))
        except UpstreamTransportError as exc:
            if not self._response_started:
                self._json_error(502, str(exc))
            else:
                self._stream_error(str(exc))
        except ValueError as exc:
            if not self._response_started:
                self._json_error(400, str(exc))
            else:
                self._stream_error(str(exc))
        except Exception as exc:
            if not self._response_started:
                self._json_error(500, f"{type(exc).__name__}: {exc}")
            else:
                self._stream_error(f"{type(exc).__name__}: {exc}")

    def _route(self) -> tuple[str, str]:
        path = urllib.parse.urlsplit(self.path).path
        parts = [urllib.parse.unquote(part) for part in path.split("/") if part]
        if len(parts) == 3 and parts[1:] == ["v1", "messages"]:
            return parts[0], "messages"
        if len(parts) == 4 and parts[1:] == ["v1", "messages", "count_tokens"]:
            return parts[0], "count_tokens"
        raise ValueError("Claude Provider gateway accepts only /{token}/v1/messages endpoints.")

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
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Request body must be UTF-8 JSON.") from exc
        if not isinstance(payload, dict):
            raise ValueError("Request body must be a JSON object.")
        return payload

    def _messages(
        self,
        token: str,
        provider_id: str,
        reasoning_effort: str,
        payload: dict[str, Any],
    ) -> None:
        config = ConfigLoader().get_provider_config(provider_id)
        model = resolve_provider_model(config, self.server.gateway._models[token])
        config["model"] = model
        if not model:
            raise ValueError(f"Provider {provider_id!r} has no model.")
        requested_model = str(payload.get("model") or "").strip()
        protocol = provider_protocol(config)
        request_payload = dict(payload)
        request_payload["model"] = model
        if reasoning_effort:
            _validate_provider_reasoning_effort(
                config,
                protocol=protocol,
                reasoning_effort=reasoning_effort,
            )
            output_config = request_payload.get("output_config")
            request_payload["output_config"] = {
                **(output_config if isinstance(output_config, dict) else {}),
                "effort": reasoning_effort,
            }
        effective_effort = reasoning_effort
        if not effective_effort:
            output_config = request_payload.get("output_config")
            effective_effort = (
                str(output_config.get("effort") or "").strip()
                if isinstance(output_config, dict)
                else ""
            )
        self.server.gateway._observe(  # type: ignore[attr-defined]
            token,
            provider_id=provider_id,
            protocol=protocol,
            requested_model=requested_model,
            provider_model=model,
            reasoning_effort=effective_effort,
            payload=request_payload,
        )
        result = dispatch_messages(config, request_payload)
        if result.stream is not None:
            with primed_stream(result.stream) as frames:
                self.send_response(200)
                self.send_header("Content-Type", result.content_type)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self._response_started = True
                for frame in frames:
                    self.wfile.write(frame)
                    self.wfile.flush()
            return
        if result.json_body is None:
            raise RuntimeError("Gateway dispatch returned no JSON body.")
        self._json_response(result.status, result.json_body)

    def _count_tokens(self, provider_id: str) -> None:
        config = ConfigLoader().get_provider_config(provider_id)
        if provider_protocol(config) != "anthropic":
            raise ValueError(
                "Claude count_tokens is available only for native Anthropic Messages Providers."
            )
        raise ValueError("Claude count_tokens forwarding is not implemented.")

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
        self._json_response(
            status,
            {"type": "error", "error": {"type": "api_error" if status >= 500 else "invalid_request_error", "message": str(message)}},
        )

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

    def _stream_error(self, message: str) -> None:
        try:
            body = json.dumps(
                {"type": "error", "error": {"type": "api_error", "message": message}},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            self.wfile.write(f"event: error\ndata: {body}\n\n".encode("utf-8"))
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, _format: str, *_args: object) -> None:
        return


def _validate_provider_reasoning_effort(
    config: dict[str, Any],
    *,
    protocol: str,
    reasoning_effort: str,
) -> None:
    if protocol not in {"responses", "anthropic"}:
        return
    features = config.get("features")
    reasoning = features.get("reasoning_effort") if isinstance(features, dict) else None
    values = reasoning.get("values") if isinstance(reasoning, dict) else None
    supported = {
        str(value or "").strip()
        for value in values
        if str(value or "").strip()
    } if isinstance(values, list) else set()
    if supported and reasoning_effort not in supported:
        raise ValueError(
            f"Provider reasoning_effort must be one of {sorted(supported)!r}; "
            f"got {reasoning_effort!r}."
        )
