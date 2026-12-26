"""OpenAI-compatible Chat Completions vision adapter using CurlHttpTransport."""
from __future__ import annotations

import json
import time
from typing import Any, Callable

from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlNetworkError, CurlResponse
from src.runtime_cancellation import raise_if_cancel_requested, sleep_with_cancel
from .vision_response import VisualResponseError, http_error_from_response


def uses_chat_completions_api(provider_cfg: dict[str, Any]) -> bool:
    """Explicitly detect providers configured for OpenAI Chat Completions (/chat/completions)."""
    api_style = str(provider_cfg.get('apiStyle') or provider_cfg.get('api_style') or '').strip().lower()
    if api_style in {'chat_completions', 'chat', 'openai_chat'}:
        return True
    auth_mode = str(provider_cfg.get('authMode') or '').strip().lower()
    if auth_mode in {'codex', 'chatgpt_plan'}:
        return False
    provider_type = str(provider_cfg.get('type') or provider_cfg.get('provider') or '').strip().lower()
    if provider_type in {'openai_chat', 'deepseek'}:
        return True
    features = provider_cfg.get('features')
    responses_api = features.get('responses_api') if isinstance(features, dict) else None
    return isinstance(responses_api, dict) and responses_api.get('supported') is False


def chat_completions_thinking_disabled(provider_cfg: dict[str, Any]) -> bool:
    """Return True when a Chat Completions provider supports disabling thinking for low-latency visual reflexes."""
    if str(provider_cfg.get('thinking') or '').strip().lower() == 'disabled':
        return True
    provider_type = str(provider_cfg.get('type') or provider_cfg.get('provider') or '').strip().lower()
    if provider_type in {'deepseek', 'kimi'}:
        return True
    features = provider_cfg.get('features')
    thinking = features.get('thinking') if isinstance(features, dict) else None
    if not isinstance(thinking, dict) or thinking.get('supported') is not True:
        return False
    transport = str(thinking.get('transport') or '').strip().lower()
    values = thinking.get('values')
    return transport == 'chat_completions' and isinstance(values, (list, tuple)) and 'disabled' in values


def _build_chat_payload(
    *,
    model: str,
    instructions: str,
    tool: dict[str, Any],
    prompt_text: str,
    images: list[tuple[str, str, str]],
    stream: bool,
    disable_thinking: bool = False,
) -> dict[str, Any]:
    user_content: list[dict[str, Any]] = [{'type': 'text', 'text': prompt_text}]
    for label, mime_type, b64 in images:
        user_content.append({'type': 'text', 'text': label})
        user_content.append({'type': 'image_url', 'image_url': {'url': f'data:{mime_type};base64,{b64}'}})
    fn_name = tool['name']
    payload: dict[str, Any] = {
        'model': model,
        'messages': [
            {'role': 'system', 'content': instructions},
            {'role': 'user', 'content': user_content},
        ],
        'tools': [{
            'type': 'function',
            'function': {
                'name': fn_name,
                'description': tool.get('description', ''),
                'parameters': tool['parameters'],
            },
        }],
        'tool_choice': {'type': 'function', 'function': {'name': fn_name}},
        'parallel_tool_calls': False,
        'stream': stream,
    }
    if disable_thinking:
        payload['thinking'] = {'type': 'disabled'}
    return payload


def request_chat_completions_function(
    *,
    transport: CurlHttpTransport,
    base_url: str,
    headers: dict[str, str],
    secrets: Any,
    model: str,
    instructions: str,
    tool: dict[str, Any],
    prompt_text: str,
    images: list[tuple[str, str, str]],
    cancel: Any,
    on_delta: Callable[[str], None] | None = None,
    disable_thinking: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Call /chat/completions via CurlHttpTransport with unsent handshake retry and optional delta streaming."""
    raise_if_cancel_requested(cancel)
    url = base_url.rstrip('/') + '/chat/completions'
    fn_name = tool['name']
    stream = on_delta is not None
    payload = _build_chat_payload(
        model=model,
        instructions=instructions,
        tool=tool,
        prompt_text=prompt_text,
        images=images,
        stream=stream,
        disable_thinking=disable_thinking,
    )
    payload_json = json.dumps(payload, ensure_ascii=False)
    req_headers = dict(headers)
    req_headers['Content-Type'] = 'application/json'
    if stream:
        req_headers['Accept'] = 'text/event-stream'

    retry_delays = (0.15, 0.35, 0.7)
    started = time.perf_counter()

    if stream:
        for attempt in range(len(retry_delays) + 1):
            raise_if_cancel_requested(cancel)
            saw_event = False
            first_event_ms: int | None = None
            chunks: list[str] = []
            seen_name: str | None = None
            transport.cancel_event = cancel
            try:
                for item in transport.stream_sse_data(
                    url=url,
                    headers=req_headers,
                    payload_json=payload_json,
                    timeout_sec=45,
                ):
                    raise_if_cancel_requested(cancel)
                    if isinstance(item, CurlResponse):
                        if 200 <= item.status_code < 300:
                            break
                        raise http_error_from_response(
                            f'ChatCompletions {fn_name}', item.status_code, item.body, secrets,
                        )
                    data = str(item or '').strip()
                    if not data or data == '[DONE]':
                        continue
                    saw_event = True
                    if first_event_ms is None:
                        first_event_ms = round((time.perf_counter() - started) * 1000)
                    event = json.loads(data)
                    choices = event.get('choices') if isinstance(event, dict) else None
                    if not isinstance(choices, list) or not choices:
                        continue
                    delta = choices[0].get('delta') if isinstance(choices[0], dict) else None
                    tool_calls = delta.get('tool_calls') if isinstance(delta, dict) else None
                    if not isinstance(tool_calls, list):
                        continue
                    for tc in tool_calls:
                        fn = tc.get('function') if isinstance(tc, dict) else None
                        if not isinstance(fn, dict):
                            continue
                        if fn.get('name'):
                            seen_name = str(fn['name'])
                        arg_delta = fn.get('arguments')
                        if isinstance(arg_delta, str) and arg_delta:
                            chunks.append(arg_delta)
                            on_delta(arg_delta)
                break
            except CurlNetworkError as exc:
                if saw_event or not exc.unsent or attempt >= len(retry_delays):
                    raise
                sleep_with_cancel(retry_delays[attempt], cancel)
            finally:
                transport.cancel_event = None
        raise_if_cancel_requested(cancel)
        if seen_name is not None and seen_name != fn_name:
            raise VisualResponseError(
                f'Expected {fn_name} tool call, got {seen_name}.',
                reason_code='wrong_or_missing_tool_call',
            )
        arguments = ''.join(chunks).strip()
        if not arguments:
            raise VisualResponseError(
                f'Expected non-empty {fn_name} tool arguments from ChatCompletions stream.',
                reason_code='empty_tool_arguments',
            )
        total_ms = round((time.perf_counter() - started) * 1000)
        return arguments, {
            'transport_kind': 'http_chat',
            'transport_ms': first_event_ms if first_event_ms is not None else total_ms,
            'inference_ms': total_ms,
        }

    body = payload_json.encode('utf-8')
    for attempt in range(len(retry_delays) + 1):
        raise_if_cancel_requested(cancel)
        try:
            resp = transport.request(
                url=url,
                method='POST',
                headers=req_headers,
                body=body,
                timeout_sec=45,
                follow_redirects=False,
                cancel_event=cancel,
            )
            break
        except CurlNetworkError as exc:
            if not exc.unsent or attempt >= len(retry_delays):
                raise
            sleep_with_cancel(retry_delays[attempt], cancel)
    raise_if_cancel_requested(cancel)
    total_ms = round((time.perf_counter() - started) * 1000)
    if resp.status_code != 200:
        raise http_error_from_response(
            f'ChatCompletions {fn_name}', resp.status_code, resp.body, secrets,
        )
    parsed = resp.json()
    choices = parsed.get('choices') if isinstance(parsed, dict) else None
    if not isinstance(choices, list) or not choices:
        raise VisualResponseError(
            f'ChatCompletions {fn_name} response missing choices.',
            reason_code='invalid_tool_response',
        )
    message = choices[0].get('message') if isinstance(choices[0], dict) else None
    tool_calls = message.get('tool_calls') if isinstance(message, dict) else None
    if not isinstance(tool_calls, list) or len(tool_calls) != 1:
        raise VisualResponseError(
            f'Expected exactly one {fn_name} tool call in ChatCompletions response.',
            reason_code='wrong_or_missing_tool_call',
        )
    fn = tool_calls[0].get('function') if isinstance(tool_calls[0], dict) else None
    if not isinstance(fn, dict) or fn.get('name') != fn_name:
        got = fn.get('name') if isinstance(fn, dict) else None
        raise VisualResponseError(
            f'Expected function {fn_name} in ChatCompletions response, got {got!r}.',
            reason_code='wrong_or_missing_tool_call',
        )
    arguments = fn.get('arguments')
    if not isinstance(arguments, str) or not arguments.strip():
        raise VisualResponseError(
            f'Expected non-empty {fn_name} arguments in ChatCompletions response.',
            reason_code='empty_tool_arguments',
        )
    return arguments, {'transport_kind': 'http_chat', 'inference_ms': total_ms}
