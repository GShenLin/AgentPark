from __future__ import annotations

import json
import time

from src.egress_contracts import create_egress_retry
from src.providers.model_recovery import ModelRecovery, is_model_unavailable
from src.providers.openai_egress_retry import OpenAIRequestRoute
from src.providers.openai_responses_stream_normalizer import OpenAIResponsesStreamEventNormalizer
from src.providers.openai_retry_policy import OpenAIRetryPolicy
from src.providers.openai_retry_policy import OpenAIRetryState
from src.providers.openai_retry_policy import OpenAITransportTimeouts
from src.providers.openai_retry_policy import is_fatal_responses_failure_code
from src.providers.openai_retry_policy import is_retryable_provider_code
from src.providers.openai_transport_errors import OpenAIHttpError
from src.providers.openai_transport_errors import OpenAITransportError
from src.runtime_cancellation import sleep_with_cancel
from src.runtime_cancellation import CancellationRequested
from src.providers.responses_stream_recovery import ResponsesToolsInterrupted, ResponsesToolExecutionObserver, tools_were_started


def _check_responses_result(result):
    """Responses may return a failed operation inside an HTTP 200 body."""
    if not isinstance(result, dict):
        return
    event_type = result.get("type")
    if event_type not in ("response.failed", "response.error", "error"):
        if result.get("status") != "failed" and not result.get("error"):
            return
        event_type = "response.failed"
    failure = OpenAIResponsesStreamEventNormalizer().provider_failure(result, event_type)
    raise OpenAIHttpError(failure.status_code, failure.message, provider_code=failure.code,
                          response_event_type=event_type, retry_scope="request")


class OpenAIRetryTransportMixin:
    def _resolve_retry_policy(self) -> OpenAIRetryPolicy:
        return OpenAIRetryPolicy.from_config(self.config)

    def _resolve_transport_timeouts(self) -> OpenAITransportTimeouts:
        return OpenAITransportTimeouts.from_config(self.config)

    def _recover_responses_unauthorized(
        self,
        headers: dict[str, str],
        *,
        recovery_stage: int,
    ) -> int | None:
        if recovery_stage < 1:
            reload_auth = getattr(self, "_reload_responses_auth_headers", None)
            if callable(reload_auth) and reload_auth(headers):
                return 1
        if recovery_stage < 2:
            refresh_auth = getattr(self, "_refresh_responses_auth_headers", None)
            if callable(refresh_auth) and refresh_auth(headers):
                return 2
        return None

    def _post_json_with_retry(self, *, endpoint, url, headers, payload_json):
        timeout = self._resolve_transport_timeouts().request_seconds
        retry_policy = self._resolve_retry_policy()
        retry_state = OpenAIRetryState(retry_policy, scope="request")
        route = OpenAIRequestRoute(create_egress_retry(), url)
        auth_recovery_stage = 0
        recovery = ModelRecovery() if endpoint == "responses" else None

        def post_once():
            result = self._curl_post_json_once(url=url, headers=headers, payload_json=payload_json, timeout_sec=timeout)
            if recovery is not None:
                _check_responses_result(result)
            return result

        while True:
            try:
                return route.attempt(self, post_once, wait_on_overload=recovery is not None)
            except OpenAIHttpError as exc:
                status_code = int(exc.status_code or 0)
                error_str = f"{endpoint}: HTTP {status_code} - {exc.response_body}"
                if recovery is not None and is_model_unavailable(exc):
                    recovery.wait(self, exc, headers=headers)
                    continue
                if status_code == 401:
                    next_auth_stage = self._recover_responses_unauthorized(
                        headers,
                        recovery_stage=auth_recovery_stage,
                    )
                    if next_auth_stage is not None:
                        auth_recovery_stage = next_auth_stage
                        retry_state = OpenAIRetryState(
                            retry_policy,
                            scope="request",
                        )
                        continue
                provider_code = exc.provider_code
                decision = (
                    retry_state.next_retry(provider_code=provider_code)
                    if not is_fatal_responses_failure_code(provider_code)
                    and exc.retry_advice.permits_retry_within(retry_policy.max_delay_seconds) and (
                        is_retryable_provider_code(provider_code)
                        or self._http_error_retryable(status_code, error_str)
                    )
                    else None
                )
                if decision is not None:
                    retry_delay = retry_policy.delay_seconds(
                        attempt=decision.attempt,
                        error_text=error_str,
                    )
                    retry_delay = max(retry_delay, exc.retry_advice.delay_seconds or 0)
                    self._emit_retry_notice(
                        error=error_str,
                        delay=retry_delay,
                        stage="openai_post_json_retry",
                        attempt=decision.attempt,
                        max_retries=decision.max_retries,
                        headers=headers,
                    )
                    sleep_with_cancel(retry_delay, self._cancel_source())
                    self._record_provider_retry_started(
                        stage="openai_post_json_retry",
                        attempt=decision.attempt,
                    )
                    continue
                raise self._responses_terminal_error(
                    endpoint=endpoint,
                    error=exc,
                    message=error_str,
                ) from exc
            except OpenAITransportError as exc:
                error_str = str(exc)
                decision = retry_state.next_retry()
                if decision is not None:
                    retry_delay = retry_policy.delay_seconds(
                        attempt=decision.attempt,
                        error_text=error_str,
                    )
                    self._emit_retry_notice(
                        error=error_str,
                        delay=retry_delay,
                        stage="openai_post_json_retry",
                        attempt=decision.attempt,
                        max_retries=decision.max_retries,
                        headers=headers,
                    )
                    sleep_with_cancel(retry_delay, self._cancel_source())
                    self._record_provider_retry_started(
                        stage="openai_post_json_retry",
                        attempt=decision.attempt,
                    )
                    continue
                message = f"{endpoint}: Error after retry budget was exhausted: {error_str}"
                raise self._responses_terminal_error(
                    endpoint=endpoint,
                    error=exc,
                    message=message,
                ) from exc

    def _stream_responses_with_retry(
        self,
        *,
        endpoint,
        url,
        headers,
        payload_json,
        stream_handler,
        thinking_stream_handler=None,
        item_event_handler=None,
    ):
        timeout = self._resolve_transport_timeouts().stream_idle_seconds
        retry_policy = self._resolve_retry_policy()
        request_retry_state = OpenAIRetryState(
            retry_policy,
            scope="request",
        )
        stream_retry_state = OpenAIRetryState(
            retry_policy,
            scope="stream",
        )
        auth_recovery_stage = 0
        attempt_index = 0
        route = OpenAIRequestRoute(create_egress_retry(), url)
        output_started = False
        recovery = ModelRecovery()

        def stream_once():
            if isinstance(item_event_handler, ResponsesToolExecutionObserver):
                item_event_handler.begin_attempt()
            return self._stream_responses_once(
                url=url, headers=headers, payload_json=payload_json, timeout_sec=timeout,
                stream_handler=stream_handler, thinking_stream_handler=thinking_stream_handler,
                item_event_handler=item_event_handler,
            )

        while True:
            try:
                attempt_index += 1
                attempt_started = time.perf_counter()
                self._emit_provider_runtime_notice(stage="openai_responses_attempt_started", message=json.dumps({
                    "attempt": attempt_index,
                }))
                response = route.attempt(
                    self, stream_once, stream=True, item_event_handler=item_event_handler,
                    output_started=output_started,
                )
                self._emit_provider_runtime_notice(stage="openai_responses_attempt_finished", message=json.dumps({
                    "attempt": attempt_index, "status": "completed",
                    "elapsed_ms": round((time.perf_counter() - attempt_started) * 1000, 3),
                }))
                return response
            except (OpenAIHttpError, OpenAITransportError) as exc:
                self._emit_provider_runtime_notice(stage="openai_responses_attempt_finished", message=json.dumps({
                    "attempt": attempt_index, "status": "failed", "error": str(exc),
                    "elapsed_ms": round((time.perf_counter() - attempt_started) * 1000, 3),
                    "tools_started": tools_were_started(item_event_handler),
                }))
                status_code = int(getattr(exc, "status_code", 0) or 0)
                error_str = str(exc)
                output_started = output_started or exc.output_started
                provider_code = (
                    exc.provider_code
                    if isinstance(exc, OpenAIHttpError)
                    else ""
                )
                structured_failure = (
                    isinstance(exc, OpenAIHttpError)
                    and exc.response_event_type == "response.failed"
                )
                fatal_structured_failure = structured_failure and (
                    is_fatal_responses_failure_code(provider_code)
                    or self._quota_error_non_retryable(error_str)
                )
                if isinstance(exc, OpenAIHttpError) and not fatal_structured_failure and is_model_unavailable(exc):
                    self._reset_responses_websocket_for_retry()
                    if exc.output_started:
                        # A new attempt owns fresh buffers. Do not let failed
                        # partial text become the fallback for an empty response.
                        self._emit_stream_text(stream_handler, "", "")
                        self._emit_stream_thinking(thinking_stream_handler, "", "", "openai_responses")
                    if tools_were_started(item_event_handler):
                        raise ResponsesToolsInterrupted(exc, retryable=True, recovery=recovery) from exc
                    recovery.wait(self, exc, headers=headers)
                    continue
                if fatal_structured_failure:
                    retryable = False
                elif structured_failure:
                    retryable = True
                else:
                    retryable = (
                        isinstance(exc, OpenAITransportError)
                        or self._http_error_retryable(status_code, error_str)
                        or is_retryable_provider_code(provider_code)
                    )
                if isinstance(exc, OpenAIHttpError) and not exc.retry_advice.permits_retry_within(retry_policy.max_delay_seconds):
                    retryable = False
                if tools_were_started(item_event_handler):
                    self._reset_responses_websocket_for_retry()
                    raise ResponsesToolsInterrupted(exc, retryable=retryable) from exc
                if status_code == 401:
                    next_auth_stage = self._recover_responses_unauthorized(
                        headers,
                        recovery_stage=auth_recovery_stage,
                    )
                    if next_auth_stage is not None:
                        auth_recovery_stage = next_auth_stage
                        self._reset_responses_websocket_for_retry()
                        request_retry_state = OpenAIRetryState(
                            retry_policy,
                            scope="request",
                        )
                        continue
                if status_code in {404, 405, 426} and self._fallback_responses_websocket_to_http(
                    reason=error_str,
                ):
                    request_retry_state = OpenAIRetryState(
                        retry_policy,
                        scope="request",
                    )
                    stream_retry_state = OpenAIRetryState(
                        retry_policy,
                        scope="stream",
                    )
                    continue
                decision = None
                retry_stage = "openai_responses_retry"
                if retryable:
                    retry_scope = str(
                        getattr(exc, "retry_scope", "stream") or "stream"
                    )
                    if retry_scope == "request":
                        decision = request_retry_state.next_retry(
                            provider_code=provider_code
                        )
                        retry_stage = "openai_responses_request_retry"
                        if decision is None and status_code not in {429, 503}:
                            decision = stream_retry_state.next_retry(
                                provider_code=provider_code
                            )
                            retry_stage = "openai_responses_retry"
                            if decision is not None:
                                request_retry_state = OpenAIRetryState(
                                    retry_policy,
                                    scope="request",
                                )
                    else:
                        decision = stream_retry_state.next_retry(
                            provider_code=provider_code
                        )
                        if decision is not None:
                            request_retry_state = OpenAIRetryState(
                                retry_policy,
                                scope="request",
                            )
                if decision is not None:
                    self._reset_responses_websocket_for_retry()
                    retry_delay = retry_policy.delay_seconds(
                        attempt=decision.attempt,
                        error_text=error_str,
                    )
                    if isinstance(exc, OpenAIHttpError):
                        retry_delay = max(retry_delay, exc.retry_advice.delay_seconds or 0)
                    self._emit_retry_notice(
                        error=error_str,
                        delay=retry_delay,
                        stage=retry_stage,
                        attempt=decision.attempt,
                        max_retries=decision.max_retries,
                        headers=headers,
                    )
                    sleep_with_cancel(retry_delay, self._cancel_source())
                    self._record_provider_retry_started(
                        stage=retry_stage,
                        attempt=decision.attempt,
                    )
                    continue
                if retryable and status_code not in {429, 503} and self._fallback_responses_websocket_to_http(
                    reason=error_str,
                ):
                    request_retry_state = OpenAIRetryState(
                        retry_policy,
                        scope="request",
                    )
                    stream_retry_state = OpenAIRetryState(
                        retry_policy,
                        scope="stream",
                    )
                    continue
                raise self._responses_terminal_error(
                    endpoint=endpoint,
                    error=exc,
                    message=f"{endpoint}: {error_str}",
                ) from exc
            except BaseException as exc:
                self._emit_provider_runtime_notice(stage="openai_responses_attempt_finished", message=json.dumps({
                    "attempt": attempt_index,
                    "status": "cancelled" if isinstance(exc, CancellationRequested) else "failed",
                    "error": str(exc), "elapsed_ms": round((time.perf_counter() - attempt_started) * 1000, 3),
                    "tools_started": tools_were_started(item_event_handler),
                }))
                raise

    @staticmethod
    def _responses_terminal_error(*, endpoint: str, error: object, message: str) -> RuntimeError:
        _ = endpoint, error
        return RuntimeError(message)
