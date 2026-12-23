"""Responses SSE/WebSocket completion checks and sanitized errors for the visual worker."""
import base64
import json
from collections.abc import Iterable
from typing import Any

from src.providers.curl_types import CurlTransportError
from src.providers.openai_transport_errors import OpenAITransportError
from src.providers.provider_errors import ProviderConfigError


class VisualPreflightError(ProviderConfigError):
    """Local credential or request preflight failure before any transport send occurred."""

    def __init__(self, message: str, *, reason_code: str = 'request_preflight_error') -> None:
        super().__init__(message)
        self.reason_code = reason_code


class VisualRequestError(RuntimeError):
    """Only status and the redacted provider diagnostic, never raw response bodies."""

    def __init__(
        self,
        message: str,
        *,
        reason_code: str | None = None,
        http_status: int | None = None,
        provider_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.http_status = http_status
        self.provider_code = provider_code
        self._reason_code_provided = reason_code is not None
        self._http_status_provided = http_status is not None
        self._has_structured_fields = (
            reason_code is not None or http_status is not None or provider_code is not None
        )


class VisualStreamError(VisualRequestError):
    """Broken or failed visual transport stream before a completed response arrived."""


class VisualResponseError(VisualRequestError):
    """Completed model response missing a valid single tool call or truncated as incomplete."""


_RETRYABLE_CURL_EXIT_CODES = frozenset({5, 6, 7, 18, 28, 35, 52, 55, 56, 92})


def valid_curl_exit_code(value: Any) -> int | None:
    """Accept only bounded integer curl exit codes (0..999), avoiding huge int-to-str conversions."""
    return value if type(value) is int and 0 <= value <= 999 else None


def _read_curl_exit_code(exc: Any) -> int | None:
    try:
        raw_code = getattr(exc, 'curl_exit_code', None)
    except Exception:
        return None
    return valid_curl_exit_code(raw_code)


def _format_transport_label(exc: Any, curl_code: int | None) -> str:
    if isinstance(exc, VisualRequestError):
        return str(exc)
    return type(exc).__name__ + (f' curl={curl_code}' if curl_code is not None else '')


def _can_review_new_frame_with_code(exc: Exception, curl_code: int | None) -> bool:
    # Incomplete model output is a subclass with its own failure semantics.
    if type(exc) is OpenAITransportError or isinstance(exc, VisualStreamError):
        return True
    if isinstance(exc, CurlTransportError):
        return curl_code in _RETRYABLE_CURL_EXIT_CODES
    return False


def transport_label(exc):
    if isinstance(exc, VisualRequestError):
        return str(exc)
    return _format_transport_label(exc, _read_curl_exit_code(exc))


def can_review_new_frame(exc: Exception) -> bool:
    """A broken visual stream may be replaced by a new observation. Never replay the request."""
    if type(exc) is OpenAITransportError or isinstance(exc, VisualStreamError):
        return True
    if isinstance(exc, CurlTransportError):
        return _read_curl_exit_code(exc) in _RETRYABLE_CURL_EXIT_CODES
    return False


def classify_transport_failure(exc: Exception) -> tuple[str, bool]:
    """Read curl_exit_code at most once and return (transport_label, can_review_new_frame)."""
    if isinstance(exc, VisualRequestError):
        return str(exc), isinstance(exc, VisualStreamError)
    curl_code = _read_curl_exit_code(exc)
    return _format_transport_label(exc, curl_code), _can_review_new_frame_with_code(exc, curl_code)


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
        raise VisualResponseError(
            f'Expected exactly one {function_name} function call in the completed response.',
            reason_code='wrong_or_missing_tool_call',
        )
    call = calls[0]
    if call.get('status', 'completed') != 'completed':
        raise VisualResponseError(
            f'Expected a completed {function_name} function call.',
            reason_code='incomplete_tool_call',
        )
    arguments = call.get('arguments')
    if not isinstance(arguments, str) or not arguments.strip():
        raise VisualResponseError(
            f'Expected non-empty {function_name} function arguments as a JSON string.',
            reason_code='empty_tool_arguments',
        )
    return arguments


def parse_stream_event(event: Any, function_name: str) -> tuple[str | None, list[dict[str, Any]] | None]:
    """Return (argument_delta, completed_output) for one parsed Responses event object."""
    if not isinstance(event, dict):
        raise VisualStreamError('Expected a Responses SSE event object.')
    event_type = event.get('type')
    if event_type in ('response.failed', 'response.incomplete', 'response.error', 'error'):
        code = explicit_event_error_code(event)
        status = explicit_event_http_status(event)
        if code == 'invalid_function_parameters' and (status is None or status == 400):
            raise VisualRequestError(
                f'Responses {function_name} rejected tool schema (invalid_function_parameters).',
                reason_code='invalid_tool_schema',
                http_status=status,
                provider_code='invalid_function_parameters',
            )
        if event_type == 'response.incomplete':
            raise VisualResponseError(
                f'Responses {function_name} request did not complete ({event_type}).',
                reason_code='incomplete_tool_call',
            )
        if status is not None:
            raise VisualStreamError(
                f'Responses {function_name} request did not complete ({event_type}, HTTP {status}).',
                reason_code='provider_http_error',
                http_status=status,
                provider_code=code,
            )
        known_reason = (
            'rate_limited' if code == 'rate_limit_exceeded'
            else 'provider_overloaded' if code == 'server_is_overloaded'
            else None
        )
        raise VisualStreamError(
            f'Responses {function_name} request did not complete ({event_type}).',
            reason_code=known_reason,
            provider_code=code,
        )
    if event_type == 'response.function_call_arguments.delta':
        delta = event.get('delta')
        return (delta if isinstance(delta, str) else None), None
    if event_type != 'response.completed':
        return None, None
    response = event.get('response')
    if not isinstance(response, dict) or response.get('status', 'completed') != 'completed':
        raise VisualResponseError('Expected a completed Responses object.', reason_code='incomplete_tool_call')
    output = response.get('output')
    if not isinstance(output, list) or any(not isinstance(item, dict) for item in output):
        raise VisualResponseError('Expected a Responses output item list.', reason_code='invalid_tool_response')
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


def explicit_event_http_status(event: Any) -> int | None:
    """Read an explicit integer HTTP status (100..599) from structured error/event dicts only."""
    if not isinstance(event, dict):
        return None
    response_obj = event.get('response') if isinstance(event.get('response'), dict) else None
    nested_err = response_obj.get('error') if isinstance(response_obj, dict) else None
    event_err = event.get('error') if isinstance(event.get('error'), dict) else None
    for obj in (nested_err, event_err, event, response_obj):
        if not isinstance(obj, dict):
            continue
        for key in ('status_code', 'http_status', 'http_status_code'):
            val = obj.get(key)
            if type(val) is int and 100 <= val <= 599:
                return val
    return None


def explicit_event_error_code(event: Any) -> str | None:
    """Read an explicit structured `code` field (never `type` or `message`) from error/failed events."""
    if not isinstance(event, dict):
        return None
    response_obj = event.get('response') if isinstance(event.get('response'), dict) else None
    nested_err = response_obj.get('error') if isinstance(response_obj, dict) else None
    event_err = event.get('error') if isinstance(event.get('error'), dict) else None
    for obj in (nested_err, event_err, event):
        if not isinstance(obj, dict):
            continue
        raw = obj.get('code')
        if isinstance(raw, str) and raw.strip():
            return raw.strip().lower()
    return None


def _structured_error_code(body: str) -> str | None:
    """Extract only structured JSON `error.code`, never inspecting untrusted message text."""
    try:
        parsed = json.loads(body)
    except (TypeError, ValueError, RecursionError):
        return None
    err = parsed.get('error') if isinstance(parsed, dict) else None
    code = err.get('code') if isinstance(err, dict) else None
    if isinstance(code, str) and code.strip():
        return code.strip().lower()
    return None


def http_error_from_response(
    label: str,
    status_code: int,
    body: str,
    secrets: Iterable[str],
) -> VisualRequestError:
    """Build a redacted VisualRequestError preserving verified HTTP status and structured error.code."""
    detail = _structured_error_message(body, secrets)
    suffix = f': {detail}' if detail else '.'
    provider_code = _structured_error_code(body)
    is_schema = status_code == 400 and provider_code == 'invalid_function_parameters'
    return VisualRequestError(
        f'{label} failed (HTTP {status_code}){suffix}',
        reason_code='invalid_tool_schema' if is_schema else 'provider_http_error',
        http_status=status_code,
        provider_code='invalid_function_parameters' if is_schema else None,
    )


def _structured_error_message(body: str, secrets: Iterable[str]) -> str:
    try:
        parsed = json.loads(body)
    except (TypeError, ValueError, RecursionError):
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
