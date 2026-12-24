"""Cancellable recovery for one model inference, independent of network retry budgets."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TypeVar

from src.providers.curl_types import CurlHttpError
from src.providers.openai_retry_policy import is_fatal_responses_failure_code
from src.providers.provider_errors import ProviderHttpError, ProviderProtocolError
from src.runtime_cancellation import cancel_source_from_agent, raise_if_cancel_requested, sleep_with_cancel


_Result = TypeVar("_Result")
MODEL_RETRY_SECONDS = 5
MODEL_RETRY_STAGE = "model_recovery_retry"


def explicit_model_status(*objects: dict) -> int | None:
    """HTTP status fields take precedence over numeric provider codes."""
    for field in ("status_code", "status", "http_status", "http_status_code", "code"):
        for obj in objects:
            value = str(obj.get(field, ""))
            if len(value) == 3 and value.isascii() and value.isdigit() and 400 <= int(value) <= 599:
                return int(value)
    return None


def model_error_status(event: dict) -> int:
    """Read a structured model error, never infer a failure from generated text."""
    error = event.get("error")
    if error is None and event.get("type") != "error":
        return 0
    if not isinstance(error, dict):
        error = event
    if status := explicit_model_status(error, event):
        return status
    code = str(error.get("code") or error.get("type") or "").strip().lower()
    if code in {"rate_limit_error", "rate_limit_exceeded", "slow_down"}:
        return 429
    return 503 if code == "server_is_overloaded" else 0


def raise_for_model_error(event: dict) -> None:
    """Surface errors embedded in a native provider's successful HTTP response."""
    error = event.get("error")
    if error is None and event.get("type") != "error":
        return
    if error is None:
        error = event
    status = model_error_status(event)
    message = str(error.get("message") or error) if isinstance(error, dict) else str(error)
    if status:
        raise ProviderHttpError(status, message)
    raise ProviderProtocolError(f"Model request failed: {message}")


def is_model_unavailable(error: BaseException) -> bool:
    if not isinstance(error, (ProviderHttpError, CurlHttpError)):
        return False
    code = getattr(error, "provider_code", "")
    if is_fatal_responses_failure_code(code) or code in {
        "credit_balance_exhausted", "usage_limit_reached", "rate_limit_exceeded",
        "rate_limit_error", "slow_down",
    }:
        return False
    # A failed SSE/WS event may carry a provider code without an HTTP status.
    return error.status_code == 503 or (
        code == "server_is_overloaded" and error.status_code in {0, 200}
    )


@dataclass
class ModelRecovery:
    attempt: int = 0

    def run(self, runtime, request: Callable[[], _Result], *, headers: Mapping[str, str]) -> _Result:
        """Only for inference calls that do not dispatch tools while streaming."""
        while True:
            try:
                return request()
            except (ProviderHttpError, CurlHttpError) as error:
                if not is_model_unavailable(error):
                    raise
                self.wait(runtime, error, headers=headers)

    def wait(self, runtime, error: ProviderHttpError | CurlHttpError, *, headers: Mapping[str, str] | None) -> None:
        import random
        from src.providers.http_retry_advice import DEFAULT_MAX_RETRY_DELAY_SECONDS, extract_retry_advice
        cancel = cancel_source_from_agent(runtime)
        raise_if_cancel_requested(cancel)
        self.attempt += 1
        advice = extract_retry_advice(error)
        jittered = MODEL_RETRY_SECONDS * random.uniform(0.8, 1.2)
        delay = min(
            DEFAULT_MAX_RETRY_DELAY_SECONDS,
            max(jittered, advice.delay_seconds) if advice.delay_seconds is not None else jittered,
        )
        runtime._emit_retry_notice(
            error=("server_is_overloaded" if getattr(error, "provider_code", "") == "server_is_overloaded"
                   and (not error.status_code or getattr(error, "response_event_type", "")) else str(error)),
            delay=delay,
            stage=MODEL_RETRY_STAGE,
            attempt=self.attempt,
            max_retries=None,
            headers=headers,
        )
        sleep_with_cancel(delay, cancel)
        raise_if_cancel_requested(cancel)
        runtime._record_provider_retry_started(stage=MODEL_RETRY_STAGE, attempt=self.attempt)
