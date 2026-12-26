from __future__ import annotations

import threading
import uuid
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from src.provider_auth.credentials import resolve_provider_request_credentials, uses_openai_oauth

from .chat_conversion import chat_request_to_canonical
from .chat_wire import canonical_result_to_chat
from .chat_wire import responses_sse_to_chat
from .codex_history import open_codex_history_stream
from .http_transport import open_json_request
from .http_transport import read_json_response
from .http_transport import resolve_upstream_request_policy
from .messages_conversion import messages_request_to_canonical
from .messages_wire import canonical_result_to_message
from .messages_wire import responses_sse_to_messages
from .provider_adapter import create_chat_adapter
from .provider_adapter import provider_protocol
from .responses_conversion import canonical_result_to_response
from .responses_conversion import responses_request_to_canonical
from .responses_passthrough import ResponsesPassthrough
from .responses_stream import collect_responses_stream


@dataclass(frozen=True)
class GatewayDispatchResult:
    status: int
    content_type: str
    json_body: dict[str, Any] | None = None
    stream: Iterable[bytes] | None = None

    def __post_init__(self) -> None:
        if (self.json_body is None) == (self.stream is None):
            raise ValueError("Gateway dispatch result requires exactly one body representation.")


_CODEX_TURN_STATE_LOCK = threading.Lock()
_CODEX_TURN_STATE_BY_SESSION: OrderedDict[str, str] = OrderedDict()
_MAX_CODEX_TURN_STATE_ENTRIES = 512


def _header_value(headers: dict[str, str] | None, name: str) -> str:
    if not isinstance(headers, dict):
        return ""
    target = name.lower()
    for key, value in headers.items():
        if str(key).strip().lower() == target:
            text = str(value or "").strip()
            if text:
                return text
    return ""


def _get_codex_turn_state(session_id: str) -> str:
    if not session_id:
        return ""
    with _CODEX_TURN_STATE_LOCK:
        value = _CODEX_TURN_STATE_BY_SESSION.get(session_id, "")
        if value:
            _CODEX_TURN_STATE_BY_SESSION.move_to_end(session_id)
        return value


def _remember_codex_turn_state(session_id: str, response_headers: dict[str, str] | None) -> None:
    if not session_id:
        return
    turn_state = _header_value(response_headers, "x-codex-turn-state")
    if not turn_state:
        return
    with _CODEX_TURN_STATE_LOCK:
        _CODEX_TURN_STATE_BY_SESSION[session_id] = turn_state
        _CODEX_TURN_STATE_BY_SESSION.move_to_end(session_id)
        while len(_CODEX_TURN_STATE_BY_SESSION) > _MAX_CODEX_TURN_STATE_ENTRIES:
            _CODEX_TURN_STATE_BY_SESSION.popitem(last=False)


def dispatch_responses(
    config: dict[str, Any],
    payload: dict[str, Any],
    *,
    client_headers: dict[str, str] | None = None,
) -> GatewayDispatchResult:
    model, request_payload = _provider_request(config, payload)
    if provider_protocol(config) == "responses":
        passthrough = ResponsesPassthrough(config)
        prepared = passthrough.prepare_request(request_payload)
        requested_stream = bool(prepared.payload.get("stream"))
        if uses_openai_oauth(config):
            def open_stream(body):
                response = _open_responses(config, body, client_headers=client_headers)
                return passthrough.transform_stream(
                    response, prepared.tools_by_wire_name, seed_tools=prepared.seed_tools,
                )

            frames = open_codex_history_stream({**prepared.payload, "stream": True}, open_stream)
            if requested_stream:
                return GatewayDispatchResult(status=200, content_type="text/event-stream", stream=frames)
            return GatewayDispatchResult(
                status=200, content_type="application/json", json_body=collect_responses_stream(frames),
            )

        response = _open_responses(config, prepared.payload, client_headers=client_headers)
        if requested_stream:
            return GatewayDispatchResult(
                status=response.status,
                content_type=response.headers.get("content-type", "application/json"),
                stream=passthrough.transform_stream(
                    response, prepared.tools_by_wire_name, seed_tools=prepared.seed_tools,
                ),
            )
        value = passthrough.transform_response(
            read_json_response(response),
            prepared.tools_by_wire_name,
            seed_tools=prepared.seed_tools,
        )
        return GatewayDispatchResult(status=200, content_type="application/json", json_body=value)

    request = responses_request_to_canonical(request_payload, model=model)
    adapter = create_chat_adapter(config)
    if request.stream:
        return GatewayDispatchResult(
            status=200,
            content_type="text/event-stream",
            stream=adapter.stream(request, response_id=f"resp_agentpark_{uuid.uuid4().hex}"),
        )
    result = adapter.complete(request)
    return GatewayDispatchResult(
        status=200,
        content_type="application/json",
        json_body=canonical_result_to_response(result, model=model),
    )


def dispatch_chat_completions(config: dict[str, Any], payload: dict[str, Any]) -> GatewayDispatchResult:
    model, request_payload = _provider_request(config, payload)
    request = chat_request_to_canonical(request_payload, model=model)
    adapter = create_chat_adapter(config)
    if request.stream:
        return GatewayDispatchResult(
            status=200,
            content_type="text/event-stream",
            stream=responses_sse_to_chat(adapter.stream(request), model=model),
        )
    result = adapter.complete(request)
    return GatewayDispatchResult(
        status=200,
        content_type="application/json",
        json_body=canonical_result_to_chat(result, model=model),
    )


def dispatch_messages(config: dict[str, Any], payload: dict[str, Any]) -> GatewayDispatchResult:
    model, request_payload = _provider_request(config, payload)
    request = messages_request_to_canonical(request_payload, model=model)
    adapter = create_chat_adapter(config)
    if request.stream:
        return GatewayDispatchResult(
            status=200,
            content_type="text/event-stream",
            stream=responses_sse_to_messages(adapter.stream(request), model=model),
        )
    result = adapter.complete(request)
    return GatewayDispatchResult(
        status=200,
        content_type="application/json",
        json_body=canonical_result_to_message(result, model=model),
    )


def _provider_request(
    config: dict[str, Any],
    payload: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    if not isinstance(payload, dict):
        raise ValueError("Gateway request body must be a JSON object.")
    model = str(config.get("model") or "").strip()
    if not model:
        raise ValueError("Gateway Provider has no model.")
    request_payload = dict(payload)
    request_payload["model"] = model
    return model, request_payload


def _open_responses(
    config: dict[str, Any],
    payload: dict[str, Any],
    *,
    client_headers: dict[str, str] | None = None,
):
    # Credentials are refreshed by their owner before sending. Never replay a
    # rejected model request here; its caller owns recovery from the response.
    credentials = resolve_provider_request_credentials(config)
    base_url = credentials.base_url.rstrip("/")
    url = base_url if base_url.endswith("/responses") else f"{base_url}/responses"
    headers = dict(credentials.headers)
    on_response_headers = None
    if uses_openai_oauth(config):
        session_id = _header_value(client_headers, "session-id") or str(payload.get("prompt_cache_key") or "").strip()
        thread_id = _header_value(client_headers, "thread-id") or session_id
        client_request_id = _header_value(client_headers, "x-client-request-id") or thread_id
        if session_id:
            headers["session-id"] = session_id
            headers["thread-id"] = thread_id
            headers["x-client-request-id"] = client_request_id
            turn_state = _header_value(client_headers, "x-codex-turn-state") or _get_codex_turn_state(session_id)
            if turn_state:
                headers["x-codex-turn-state"] = turn_state
            on_response_headers = lambda resp_headers: _remember_codex_turn_state(session_id, resp_headers)
    return open_json_request(
        url=url,
        headers=headers,
        payload=payload,
        policy=resolve_upstream_request_policy(config),
        stream=bool(payload.get("stream")),
        responses_egress=True,
        on_response_headers=on_response_headers,
    )


__all__ = [
    "GatewayDispatchResult",
    "dispatch_chat_completions",
    "dispatch_messages",
    "dispatch_responses",
]
