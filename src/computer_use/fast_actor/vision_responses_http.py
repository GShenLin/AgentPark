"""OpenAI Responses HTTP POST and SSE streaming transport using CurlHttpTransport."""
from __future__ import annotations

from collections.abc import Iterable
import json
import time
from typing import Any, Callable

from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlNetworkError, CurlResponse
from src.runtime_cancellation import raise_if_cancel_requested, sleep_with_cancel
from .vision_response import (
    VisualStreamError,
    _completed_function_arguments,
    extract_function_arguments,
    http_error_from_response,
    parse_stream_event,
    visual_content,
)


def build_responses_payload(
    *,
    model: str,
    instructions: str,
    tool: dict[str, Any],
    prompt_text: str,
    images: list[tuple[str, str, str]],
    provider_cfg: dict[str, Any],
    reasoning_effort: str | None,
) -> dict[str, Any]:
    """Build the OpenAI Responses API request payload for a single visual function call."""
    function_name = tool['name']
    payload: dict[str, Any] = {
        'model': model,
        'instructions': instructions,
        'input': [{'type': 'message', 'role': 'user', 'content': visual_content(prompt_text, images, function_name)}],
        'tools': [tool],
        'tool_choice': {'type': 'function', 'name': function_name},
        'parallel_tool_calls': False,
        'stream': True,
    }
    if str(provider_cfg.get('authMode') or '').strip().lower() in {'codex', 'chatgpt_plan'}:
        payload['store'] = False
    if reasoning_effort:
        payload['reasoning'] = {'effort': reasoning_effort}
    return payload

_HANDSHAKE_RETRY_DELAYS = (0.15, 0.35, 0.7)


def request_responses_http(
    *,
    transport: CurlHttpTransport,
    url: str,
    headers: dict[str, str],
    payload_json: str,
    function_name: str,
    secrets: Any,
    cancel: Any,
    sleep_fn: Callable[[float, Any], None],
) -> tuple[str, dict[str, Any]]:
    """Send a non-delta Responses POST via CurlHttpTransport with unsent handshake retry."""
    body = payload_json.encode('utf-8')
    started = time.perf_counter()
    for attempt in range(len(_HANDSHAKE_RETRY_DELAYS) + 1):
        raise_if_cancel_requested(cancel)
        try:
            resp = transport.request(
                url=url,
                method='POST',
                headers=headers,
                body=body,
                timeout_sec=45,
                follow_redirects=False,
                cancel_event=cancel,
            )
            break
        except CurlNetworkError as exc:
            if not exc.unsent or attempt >= len(_HANDSHAKE_RETRY_DELAYS):
                raise
            sleep_fn(_HANDSHAKE_RETRY_DELAYS[attempt], cancel)
    raise_if_cancel_requested(cancel)
    total_ms = round((time.perf_counter() - started) * 1000)
    metrics = {'transport_kind': 'http', 'inference_ms': total_ms}
    if resp.status_code != 200:
        raise http_error_from_response(
            f'Responses {function_name} request',
            resp.status_code,
            resp.body,
            secrets,
        )
    return _completed_function_arguments(resp.body, function_name), metrics


def stream_responses_http_sse(
    *,
    transport: CurlHttpTransport,
    url: str,
    headers: dict[str, str],
    payload_json: str,
    function_name: str,
    secrets: Any,
    cancel: Any,
    on_delta: Callable[[str], None],
    sleep_fn: Callable[[float, Any], None],
) -> tuple[str, dict[str, Any]]:
    """Stream Responses SSE argument deltas via CurlHttpTransport with unsent handshake retry."""
    started = time.perf_counter()
    for attempt in range(len(_HANDSHAKE_RETRY_DELAYS) + 1):
        raise_if_cancel_requested(cancel)
        saw_event = False
        first_event_ms: int | None = None
        completed_output: list[dict[str, Any]] | None = None
        transport.cancel_event = cancel
        try:
            for item in transport.stream_sse_data(
                url=url,
                headers=headers,
                payload_json=payload_json,
                timeout_sec=45,
            ):
                raise_if_cancel_requested(cancel)
                if isinstance(item, CurlResponse):
                    if 200 <= item.status_code < 300:
                        break
                    raise http_error_from_response(
                        f'Responses {function_name} request',
                        item.status_code,
                        item.body,
                        secrets,
                    )
                data = str(item or '').strip()
                if not data or data == '[DONE]':
                    continue
                saw_event = True
                if first_event_ms is None:
                    first_event_ms = round((time.perf_counter() - started) * 1000)
                delta, output = parse_stream_event(json.loads(data), function_name)
                if delta is not None:
                    on_delta(delta)
                if output is not None:
                    if completed_output is not None:
                        raise VisualStreamError('Expected a single response.completed event.')
                    completed_output = output
            break
        except CurlNetworkError as exc:
            if saw_event or not exc.unsent or attempt >= len(_HANDSHAKE_RETRY_DELAYS):
                raise
            sleep_fn(_HANDSHAKE_RETRY_DELAYS[attempt], cancel)
        finally:
            transport.cancel_event = None
    raise_if_cancel_requested(cancel)
    total_ms = round((time.perf_counter() - started) * 1000)
    metrics = {
        'transport_kind': 'http',
        'transport_ms': first_event_ms if first_event_ms is not None else total_ms,
        'inference_ms': total_ms,
    }
    return extract_function_arguments(completed_output, function_name), metrics


def execute_responses_http(
    *,
    transport: CurlHttpTransport,
    url: str,
    headers: dict[str, str],
    payload_json: str,
    function_name: str,
    secrets: Iterable[str],
    cancel: Any,
    on_delta: Callable[[str], None] | None,
    sleep_fn: Callable[[float, Any], None] = sleep_with_cancel,
) -> tuple[str, dict[str, Any]]:
    """Dispatch to streaming or buffered Responses HTTP SSE transport."""
    if on_delta is not None:
        return stream_responses_http_sse(
            transport=transport,
            url=url,
            headers=headers,
            payload_json=payload_json,
            function_name=function_name,
            secrets=secrets,
            cancel=cancel,
            on_delta=on_delta,
            sleep_fn=sleep_fn,
        )
    return request_responses_http(
        transport=transport,
        url=url,
        headers=headers,
        payload_json=payload_json,
        function_name=function_name,
        secrets=secrets,
        cancel=cancel,
        sleep_fn=sleep_fn,
    )
