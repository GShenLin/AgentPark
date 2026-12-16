"""Responses SSE/WebSocket completion checks and sanitized errors for the visual worker."""
import json
from collections.abc import Iterable
from typing import Any


def extract_function_arguments(completed_output: list[dict[str, Any]] | None, function_name: str) -> str:
    if completed_output is None:
        raise RuntimeError('Responses stream ended without response.completed.')
    calls = [item for item in completed_output if item.get('type') == 'function_call']
    if len(calls) != 1 or calls[0].get('name') != function_name:
        raise RuntimeError(f'Expected exactly one {function_name} function call in the completed response.')
    call = calls[0]
    if call.get('status', 'completed') != 'completed':
        raise RuntimeError(f'Expected a completed {function_name} function call.')
    arguments = call.get('arguments')
    if not isinstance(arguments, str) or not arguments.strip():
        raise RuntimeError(f'Expected non-empty {function_name} function arguments as a JSON string.')
    return arguments


def parse_stream_event(event: Any, function_name: str) -> tuple[str | None, list[dict[str, Any]] | None]:
    """Return (argument_delta, completed_output) for one parsed Responses event object."""
    if not isinstance(event, dict):
        raise RuntimeError('Expected a Responses SSE event object.')
    event_type = event.get('type')
    if event_type in ('response.failed', 'response.incomplete', 'response.error', 'error'):
        raise RuntimeError(f'Responses {function_name} request did not complete ({event_type}).')
    if event_type == 'response.function_call_arguments.delta':
        delta = event.get('delta')
        return (delta if isinstance(delta, str) else None), None
    if event_type != 'response.completed':
        return None, None
    response = event.get('response')
    if not isinstance(response, dict) or response.get('status', 'completed') != 'completed':
        raise RuntimeError('Expected a completed Responses object.')
    output = response.get('output')
    if not isinstance(output, list) or any(not isinstance(item, dict) for item in output):
        raise RuntimeError('Expected a Responses output item list.')
    return None, output


def _completed_function_arguments(body: str, function_name: str) -> str:
    completed_output: list[dict[str, Any]] | None = None
    for raw_line in body.split('\n'):
        line = raw_line.strip()
        if not line.startswith('data:'):
            continue
        data = line[5:].strip()
        if not data or data == '[DONE]':
            continue
        _, output = parse_stream_event(json.loads(data), function_name)
        if output is not None:
            if completed_output is not None:
                raise RuntimeError('Expected a single response.completed event.')
            completed_output = output
    return extract_function_arguments(completed_output, function_name)


def _structured_error_message(body: str, secrets: Iterable[str]) -> str:
    try:
        parsed = json.loads(body)
    except (TypeError, ValueError):
        return ''
    err = parsed.get('error') if isinstance(parsed, dict) else None
    message = err.get('message') if isinstance(err, dict) else None
    if not isinstance(message, str) or not message.strip():
        return ''
    # Strip credentials before applying the display limit, including bare bearer tokens.
    sensitive = set()
    for secret in secrets:
        value = secret.strip()
        if value:
            sensitive.add(value)
            scheme, _, token = value.partition(' ')
            if scheme.lower() == 'bearer' and token.strip():
                sensitive.add(token.strip())
    text = message
    for value in sorted(sensitive, key=len, reverse=True):
        text = text.replace(value, '[redacted]')
    return text.strip()[:240]
