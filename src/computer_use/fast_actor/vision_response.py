"""Responses SSE/WebSocket completion checks and sanitized errors for the visual worker."""
import base64
import json
from collections.abc import Iterable
from typing import Any

from src.providers.curl_types import CurlTransportError
from src.providers.openai_transport_errors import OpenAITransportError


class VisualRequestError(RuntimeError):
    """Only status and the redacted provider diagnostic, never raw response bodies."""


class VisualStreamError(VisualRequestError):
    """Broken or failed visual transport stream before a completed response arrived."""


class VisualResponseError(VisualRequestError):
    """Completed model response missing a valid single tool call or truncated as incomplete."""


def transport_label(exc):
    if isinstance(exc, VisualRequestError):
        return str(exc)
    code = getattr(exc, 'curl_exit_code', None)
    return type(exc).__name__ + (f' curl={code}' if type(code) is int else '')


def can_review_new_frame(exc: Exception) -> bool:
    """A broken visual stream may be replaced by a new observation. Never replay the request."""
    # Incomplete model output is a subclass with its own failure semantics.
    return (type(exc) is OpenAITransportError or
            isinstance(exc, VisualStreamError) or
            isinstance(exc, CurlTransportError) and exc.curl_exit_code in {5, 6, 7, 18, 28, 35, 52, 55, 56, 92})


def visual_content(prompt_text, images, function_name):
    """Preserve the current frame and detailed comparison pairs. Scale historical scene context."""
    content = [{'type': 'input_text', 'text': prompt_text}]
    for index, (label, mime_type, b64) in enumerate(images):
        content.append({'type': 'input_text', 'text': label})
        preview = ((function_name == 'live_game' and index < len(images)-1)
                   or (function_name == 'verify_effect' and
                       label.startswith(('OLDER landmark', 'Motion sample', 'BEFORE movement'))))
        image = {'type': 'input_image'}
        if preview:
            mime_type, b64 = _preview(mime_type, b64)
            image['detail'] = 'low'
        image['image_url'] = f'data:{mime_type};base64,{b64}'
        content.append(image)
    return content


def _preview(mime_type: str, data: str) -> tuple[str, str]:
    import cv2
    import numpy as np
    raw = np.frombuffer(base64.b64decode(data, validate=True), dtype=np.uint8)
    pixels = cv2.imdecode(raw, cv2.IMREAD_COLOR)
    if pixels is None:
        raise ValueError('Invalid historical viewport.')
    scale = 512 / max(pixels.shape[:2])
    if scale >= 1:
        return mime_type, data
    size = tuple(max(1, round(n * scale)) for n in pixels.shape[1::-1])
    resized = cv2.resize(pixels, size, interpolation=cv2.INTER_AREA)
    ok, encoded = cv2.imencode('.jpg', resized, [cv2.IMWRITE_JPEG_QUALITY, 75])
    if not ok:
        raise ValueError('Could not encode historical viewport.')
    return 'image/jpeg', base64.b64encode(encoded).decode('ascii')


def extract_function_arguments(completed_output: list[dict[str, Any]] | None, function_name: str) -> str:
    if completed_output is None:
        raise VisualStreamError('Responses stream ended without response.completed.')
    calls = [item for item in completed_output if item.get('type') == 'function_call']
    if len(calls) != 1 or calls[0].get('name') != function_name:
        raise VisualResponseError(f'Expected exactly one {function_name} function call in the completed response.')
    call = calls[0]
    if call.get('status', 'completed') != 'completed':
        raise VisualResponseError(f'Expected a completed {function_name} function call.')
    arguments = call.get('arguments')
    if not isinstance(arguments, str) or not arguments.strip():
        raise VisualResponseError(f'Expected non-empty {function_name} function arguments as a JSON string.')
    return arguments


def parse_stream_event(event: Any, function_name: str) -> tuple[str | None, list[dict[str, Any]] | None]:
    """Return (argument_delta, completed_output) for one parsed Responses event object."""
    if not isinstance(event, dict):
        raise VisualStreamError('Expected a Responses SSE event object.')
    event_type = event.get('type')
    if event_type in ('response.failed', 'response.incomplete', 'response.error', 'error'):
        detail = event.get('error')
        if isinstance(detail, dict) and detail.get('code') == 'invalid_function_parameters':
            raise VisualRequestError(f'Responses {function_name} rejected tool schema (invalid_function_parameters).')
        if event_type == 'response.incomplete':
            raise VisualResponseError(f'Responses {function_name} request did not complete ({event_type}).')
        raise VisualStreamError(f'Responses {function_name} request did not complete ({event_type}).')
    if event_type == 'response.function_call_arguments.delta':
        delta = event.get('delta')
        return (delta if isinstance(delta, str) else None), None
    if event_type != 'response.completed':
        return None, None
    response = event.get('response')
    if not isinstance(response, dict) or response.get('status', 'completed') != 'completed':
        raise VisualResponseError('Expected a completed Responses object.')
    output = response.get('output')
    if not isinstance(output, list) or any(not isinstance(item, dict) for item in output):
        raise VisualResponseError('Expected a Responses output item list.')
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
                raise VisualStreamError('Expected a single response.completed event.')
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
