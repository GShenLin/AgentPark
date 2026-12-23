"""Unit tests for bounded, closed-set ParallelAdvisor transport and metadata diagnostics."""
from __future__ import annotations

import json

from src.computer_use.fast_actor.advisory_diagnostics import MAX_ADVISORY_ERROR_CHARS, format_advisory_error
from src.computer_use.fast_actor.structured_review_trace import StructuredReviewExpired
from src.computer_use.fast_actor.vision_response import (
    VisualPreflightError,
    VisualRequestError,
    VisualResponseError,
    VisualStreamError,
)
from src.providers.curl_types import (
    CurlHttpError,
    CurlNetworkError,
    CurlResponse,
    CurlTransportError,
    CurlTransportTimeout,
)
from src.providers.openai_transport_errors import (
    OpenAIHttpError,
    OpenAIResponseIncompleteError,
    OpenAITransportError,
)
from src.providers.provider_errors import (
    ProviderConfigError,
    ProviderHttpError,
    ProviderInputError,
    ProviderProtocolError,
    ProviderTransportError,
)

_SECRET = 'secret_advisor_marker_9f21a'
_CREDS = 'Bearer sk-live-secret-token-999'
_PATH = r'C:\Users\secret\vault\token.json'
_IMG_B64 = 'data:image/jpeg;base64,/9j/SECRETIMAGEPAYLOAD'


def test_format_advisory_error_structured_visual_and_http_cases():
    assert format_advisory_error(
        VisualResponseError(f'Expected submit_advice, got {_SECRET}', reason_code='wrong_or_missing_tool_call')
    ) == 'VisualResponseError: unexpected or missing tool call'
    assert format_advisory_error(
        VisualResponseError(_SECRET, reason_code='incomplete_tool_call')
    ) == 'VisualResponseError: incomplete or truncated tool call'
    assert format_advisory_error(
        VisualResponseError(_SECRET, reason_code='empty_tool_arguments')
    ) == 'VisualResponseError: empty tool arguments'
    assert format_advisory_error(
        VisualResponseError(_SECRET, reason_code='invalid_tool_response')
    ) == 'VisualResponseError: invalid tool response'

    # Never match substrings in untyped text or echo untrusted reason_code.
    untyped_resp = format_advisory_error(VisualResponseError(f'{_SECRET} response.incomplete Expected function'))
    assert untyped_resp == 'VisualResponseError: invalid tool response'
    assert _SECRET not in untyped_resp and 'incomplete' not in untyped_resp
    assert format_advisory_error(
        VisualResponseError(_SECRET, reason_code=_SECRET)
    ) == 'VisualResponseError: invalid tool response'

    assert format_advisory_error(
        VisualStreamError(f'{_SECRET} (HTTP 418)')
    ) == 'VisualStreamError: stream interrupted before completed response'
    assert format_advisory_error(
        VisualStreamError(_SECRET, http_status=502)
    ) == 'VisualStreamError: stream interrupted (HTTP 502)'
    assert format_advisory_error(
        VisualStreamError(_SECRET, http_status=True)  # type: ignore[arg-type]
    ) == 'VisualStreamError: stream interrupted before completed response'

    assert format_advisory_error(
        VisualRequestError(f'{_SECRET} {_CREDS} {_PATH} {_IMG_B64}', reason_code='provider_http_error', http_status=503)
    ) == 'VisualRequestError: provider request failed (HTTP 503)'
    # Misleading 503 message mentioning invalid_function_parameters stays HTTP 503.
    misleading = format_advisory_error(
        VisualRequestError(
            f'{_SECRET} invalid_function_parameters',
            reason_code='provider_http_error',
            http_status=503,
        )
    )
    assert misleading == 'VisualRequestError: provider request failed (HTTP 503)'
    assert 'invalid_tool_schema' not in misleading

    assert format_advisory_error(
        VisualRequestError(
            _SECRET,
            reason_code='invalid_tool_schema',
            http_status=400,
            provider_code='invalid_function_parameters',
        )
    ) == 'VisualRequestError: provider rejected tool schema (invalid_tool_schema, HTTP 400)'
    assert format_advisory_error(
        VisualRequestError(_SECRET, reason_code='invalid_tool_schema')
    ) == 'VisualRequestError: provider rejected tool schema (invalid_tool_schema)'
    # Untyped text cannot fabricate HTTP 418; invalid status bounds ignored.
    untyped_req = format_advisory_error(VisualRequestError(f'{_SECRET} (HTTP 418)'))
    assert untyped_req == 'VisualRequestError: provider request failed'
    assert '418' not in untyped_req and _SECRET not in untyped_req
    assert format_advisory_error(
        VisualRequestError(_SECRET, http_status=999)
    ) == 'VisualRequestError: provider request failed'


def test_format_advisory_error_provider_curl_and_stable_conventions():
    assert format_advisory_error(
        VisualPreflightError(_CREDS, reason_code='credential_error')
    ) == 'ProviderConfigError: credential resolution failed'
    assert format_advisory_error(
        VisualPreflightError(_CREDS, reason_code=_SECRET)
    ) == 'ProviderConfigError: request preflight failed'
    assert format_advisory_error(ProviderConfigError(_PATH)) == 'ProviderConfigError: provider configuration invalid'

    assert format_advisory_error(
        OpenAIHttpError(503, json.dumps({'error': {'message': f'{_SECRET} invalid_function_parameters'}}))
    ) == 'OpenAIHttpError: HTTP 503'
    assert format_advisory_error(
        OpenAIHttpError(400, json.dumps({'error': {'code': 'invalid_function_parameters', 'message': _SECRET}}))
    ) == 'OpenAIHttpError: provider rejected tool schema (invalid_tool_schema, HTTP 400)'
    assert format_advisory_error(ProviderHttpError(502, _SECRET)) == 'ProviderHttpError: HTTP 502'
    assert format_advisory_error(ProviderHttpError(0, _SECRET)) == 'ProviderHttpError: provider HTTP error'

    assert format_advisory_error(
        CurlTransportTimeout(_SECRET, phase='first_byte')
    ) == 'CurlTransportTimeout: transport timeout (first_byte)'
    assert format_advisory_error(
        CurlHttpError(CurlResponse(body=_SECRET, status_code=504))
    ) == 'CurlHttpError: HTTP 504'
    assert format_advisory_error(CurlNetworkError(_SECRET, unsent=False, curl_exit_code=56)) == 'CurlNetworkError curl=56'
    assert format_advisory_error(CurlTransportError(_SECRET, curl_exit_code=28)) == 'CurlTransportError curl=28'
    for bad_code in (0, -1, 256, 99999, True):
        assert format_advisory_error(
            CurlTransportError(_SECRET, curl_exit_code=bad_code)  # type: ignore[arg-type]
        ) == 'CurlTransportError'

    # Preserve existing stable labels used by advisory and visual recovery contracts.
    assert format_advisory_error(RuntimeError(_SECRET)) == 'RuntimeError'
    assert format_advisory_error(OpenAITransportError(_SECRET)) == 'OpenAITransportError'
    assert format_advisory_error(
        OpenAIResponseIncompleteError(response={'id': _SECRET}, reason=_SECRET)
    ) == 'OpenAIResponseIncompleteError'
    assert format_advisory_error(ProviderTransportError(_SECRET)) == 'ProviderTransportError'
    assert format_advisory_error(ProviderProtocolError(_SECRET)) == 'ProviderProtocolError'
    assert format_advisory_error(ProviderInputError(_SECRET)) == 'ProviderInputError'
    assert format_advisory_error(StructuredReviewExpired(_SECRET)) == 'StructuredReviewExpired'
    assert format_advisory_error(TimeoutError(_SECRET)) == 'TimeoutError'
    assert format_advisory_error(json.JSONDecodeError(_SECRET, _SECRET, 0)) == 'JSONDecodeError'


def test_format_advisory_error_rejects_dynamic_names_and_spoofed_attrs():
    dynamic_exc = type(_SECRET, (Exception,), {'curl_exit_code': 28, 'http_status': 418})(_SECRET)
    assert format_advisory_error(dynamic_exc) == 'UnknownError'

    dynamic_rt = type(_SECRET, (RuntimeError,), {})(_SECRET)
    assert format_advisory_error(dynamic_rt) == 'UnknownError'

    dynamic_vis = type(_SECRET, (VisualRequestError,), {})(_SECRET, http_status=503)
    assert format_advisory_error(dynamic_vis) == 'VisualRequestError: provider request failed (HTTP 503)'

    spoofed_rt = RuntimeError(_SECRET)
    spoofed_rt.curl_exit_code = 28  # type: ignore[attr-defined]
    spoofed_rt.http_status = 418  # type: ignore[attr-defined]
    assert format_advisory_error(spoofed_rt) == 'RuntimeError'

    class HostileAttrError(VisualRequestError):
        def __init__(self, msg: str):
            RuntimeError.__init__(self, msg)

        @property
        def http_status(self):
            raise RuntimeError(_SECRET)

        @property
        def reason_code(self):
            raise RuntimeError(_SECRET)

    assert format_advisory_error(HostileAttrError(_SECRET)) == 'VisualRequestError: provider request failed'


def test_format_advisory_error_rejects_str_subclasses_without_invoking_overrides():
    invoked: list[str] = []

    class ForgedFormatStr(str):
        def strip(self, *args, **kwargs):
            invoked.append('strip')
            return self

        def lower(self):
            invoked.append('lower')
            return self

        def __format__(self, spec):
            invoked.append('format')
            return 'MARKER' * 60

    class ExplodingStr(str):
        def strip(self, *args, **kwargs):
            raise RuntimeError(f'strip {_SECRET}')

        def lower(self):
            raise RuntimeError(f'lower {_SECRET}')

        def __format__(self, spec):
            raise RuntimeError(f'format {_SECRET}')

    timeout_forged = CurlTransportTimeout('ignored', phase=ForgedFormatStr('first_byte'))
    timeout_msg = format_advisory_error(timeout_forged)
    assert timeout_msg == 'CurlTransportTimeout: transport timeout'
    assert 'MARKER' not in timeout_msg and len(timeout_msg) <= MAX_ADVISORY_ERROR_CHARS

    timeout_exploding = CurlTransportTimeout('ignored', phase=ExplodingStr('upload'))
    assert format_advisory_error(timeout_exploding) == 'CurlTransportTimeout: transport timeout'

    for cls in (ForgedFormatStr, ExplodingStr):
        assert format_advisory_error(
            VisualResponseError('ignored', reason_code=cls('wrong_or_missing_tool_call'))
        ) == 'VisualResponseError: invalid tool response'
        assert format_advisory_error(
            VisualRequestError(
                'ignored',
                reason_code=cls('invalid_tool_schema'),
                provider_code=cls('invalid_function_parameters'),
                http_status=400,
            )
        ) == 'VisualRequestError: provider request failed (HTTP 400)'
        assert format_advisory_error(
            VisualRequestError('ignored', reason_code=cls('invalid_tool_schema'))
        ) == 'VisualRequestError: provider request failed'
        assert format_advisory_error(
            VisualPreflightError('ignored', reason_code=cls('credential_error'))
        ) == 'ProviderConfigError: request preflight failed'
        openai_http = OpenAIHttpError(400, '{}')
        openai_http.provider_code = cls('invalid_function_parameters')
        assert format_advisory_error(openai_http) == 'OpenAIHttpError: HTTP 400'

    assert invoked == []

    for valid_phase in ('upload', 'first_byte', 'stream_idle', 'request'):
        assert format_advisory_error(
            CurlTransportTimeout('ignored', phase=valid_phase)
        ) == f'CurlTransportTimeout: transport timeout ({valid_phase})'
    assert format_advisory_error(
        VisualResponseError('ignored', reason_code='wrong_or_missing_tool_call')
    ) == 'VisualResponseError: unexpected or missing tool call'
    assert format_advisory_error(
        VisualRequestError(
            'ignored',
            reason_code='invalid_tool_schema',
            provider_code='invalid_function_parameters',
            http_status=400,
        )
    ) == 'VisualRequestError: provider rejected tool schema (invalid_tool_schema, HTTP 400)'
    assert format_advisory_error(
        VisualPreflightError('ignored', reason_code='credential_error')
    ) == 'ProviderConfigError: credential resolution failed'
    assert format_advisory_error(
        OpenAIHttpError(400, '{}', provider_code='invalid_function_parameters')
    ) == 'OpenAIHttpError: provider rejected tool schema (invalid_tool_schema, HTTP 400)'
