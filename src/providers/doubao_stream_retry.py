"""Retry one Doubao stream or continue the turn from its dispatched tools."""
from collections.abc import Callable

from src.providers.doubao_agent_common import _CurlHTTPError, _ResponsesIncompleteError, format_doubao_http_error
from src.providers.model_recovery import ModelRecovery, is_model_unavailable
from src.providers.responses_stream_recovery import (
    ResponsesToolExecutionObserver, ResponsesToolsInterrupted, tools_were_started,
)
from src.runtime_cancellation import CancellationRequested


def retry_doubao_stream(
    runtime, request: Callable[[], dict], *, endpoint: str, url: str, headers: dict,
    payload_json: str, stage: str, max_retries: int, retry_delay: float, item_event_handler=None,
) -> dict:
    recovery = ModelRecovery()
    attempt = 0
    delay = float(retry_delay)
    while True:
        if isinstance(item_event_handler, ResponsesToolExecutionObserver):
            item_event_handler.begin_attempt()
        try:
            return request()
        except CancellationRequested:
            raise
        except _ResponsesIncompleteError as exc:
            raise RuntimeError(str(exc)) from exc
        except _CurlHTTPError as exc:
            if is_model_unavailable(exc):
                if tools_were_started(item_event_handler):
                    raise ResponsesToolsInterrupted(exc, retryable=True, recovery=recovery) from exc
                recovery.wait(runtime, exc, headers=headers)
                continue
            if exc.status_code == 400:
                runtime._dump_http_400_request(
                    endpoint=endpoint, url=url, method="POST", headers=headers, payload_json=payload_json,
                    status_code=exc.status_code, response_body=exc.response_body,
                )
            error = format_doubao_http_error(exc.status_code, exc.response_body)
            retryable = runtime._http_status_retryable(exc.status_code)
            if tools_were_started(item_event_handler):
                raise ResponsesToolsInterrupted(exc, retryable=retryable) from exc
            if not retryable or attempt >= max_retries:
                raise RuntimeError(error) from exc
        except Exception as exc:
            if tools_were_started(item_event_handler):
                raise ResponsesToolsInterrupted(exc, retryable=True) from exc
            error = str(exc)
            if attempt >= max_retries:
                raise RuntimeError(f"Error after {max_retries} retries: {error}") from exc
        attempt += 1
        runtime._wait_for_retry_with_jitter(
            error=error, base_delay=delay, stage=stage, attempt=attempt, max_retries=max_retries,
            headers=headers,
        )
        delay *= 2
