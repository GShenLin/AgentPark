from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Callable, Literal, TypedDict
import json
import random
import re
import time

from src.providers.sse_debug import ProviderSseDebugMixin
from src.providers.model_recovery import MODEL_RETRY_STAGE
from src.runtime_cancellation import cancel_source_from_agent, raise_if_cancel_requested, sleep_with_cancel
from src.runtime_context.provider_request_usage import (
    PROVIDER_REQUEST_COMPLETED_STAGE,
    PROVIDER_REQUEST_SUMMARY_STAGE,
)
from src.tool.tool_event_protocol import RuntimeNoticeEvent


class ProviderRetryNotice(TypedDict):
    error: str
    attempt: int
    max_retries: int
    retry_at_ms: int


class ModelRetryNotice(TypedDict):
    reason: Literal["model_unavailable"]
    error: str
    attempt: int
    max_retries: None
    retry_at_ms: int


_HTTP_ERROR = re.compile(r"\bHTTP(?: Error)?[ :]+(\d{3})(?:\s*[-:]\s*(.*))?", re.I | re.S)
_SENSITIVE_HEADERS = {"authorization", "proxy-authorization", "api-key", "x-api-key", "x-goog-api-key"}
_MAX_RETRY_ERROR_LENGTH = 240


def _retry_display_error(error: str, headers: Mapping[str, str] | None) -> str:
    # HTTP diagnostics may append entire response documents. Prefer the provider's
    # structured error message, not the raw response preview or markup.
    text = error.partition("; body=")[0].partition(". Response:")[0].strip()
    if text.startswith("Unexpected response format: "):
        text = "Unexpected response format"
    match = _HTTP_ERROR.search(text)
    if match:
        status, detail = match.groups()
        detail = (detail or "").removeprefix("Response:").strip()
        if detail.startswith(("{", "[")):
            try:
                payload = json.loads(detail)
            except json.JSONDecodeError:
                payload = None
            envelope = payload.get("error", payload) if isinstance(payload, dict) else None
            detail = envelope.get("message", "") if isinstance(envelope, dict) else envelope
            detail = detail.strip() if isinstance(detail, str) else ""
        if detail.startswith("<"):
            detail = ""
        text = f"HTTP {status}: {detail}" if detail else f"HTTP {status}"

    for name, value in (headers or {}).items():
        if value and name.lower() in _SENSITIVE_HEADERS:
            text = text.replace(value, "[redacted]")
            if name.lower() in {"authorization", "proxy-authorization"}:
                _, _, credential = value.partition(" ")
                if credential:
                    text = text.replace(credential.strip(), "[redacted]")
    text = " ".join(text.split()) or "Provider request failed"
    if len(text) > _MAX_RETRY_ERROR_LENGTH:
        text = text[:_MAX_RETRY_ERROR_LENGTH - 1] + "…"
    return text


def emit_provider_runtime_notice(
    callback: Callable[[dict[str, Any]], None] | None,
    *,
    provider: str,
    message: str,
    stage: str,
    source: str = "provider_runtime",
    retry: ProviderRetryNotice | ModelRetryNotice | None = None,
) -> None:
    if not callable(callback):
        return
    event = RuntimeNoticeEvent(
        message=message,
        source=source,
        stage=stage,
        provider=str(provider or "").strip() or None,
    ).to_payload()
    if retry is not None:
        event["retry"] = retry
    callback(event)


class ProviderRuntimeEventMixin(ProviderSseDebugMixin):
    def _emit_provider_runtime_notice(
        self, *, message: str, stage: str, retry: ProviderRetryNotice | ModelRetryNotice | None = None
    ) -> None:
        emit_provider_runtime_notice(
            getattr(self, "tool_event_callback", None),
            provider=getattr(self, "provider_name", "provider"),
            message=message,
            stage=stage,
            retry=retry,
        )

    def _emit_retry_notice(
        self,
        *,
        error: str,
        delay: float,
        stage: str,
        attempt: int,
        max_retries: int | None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        display_error = _retry_display_error(error, headers)
        delay = max(0.0, delay)
        deadline = (time.time_ns() + round(delay * 1_000_000_000)) // 1_000_000
        retry: ProviderRetryNotice | ModelRetryNotice
        if max_retries is None:
            if stage != MODEL_RETRY_STAGE:
                raise ValueError("Only model recovery supports unlimited retries")
            retry = ModelRetryNotice(reason="model_unavailable", error=display_error,
                                     attempt=attempt, max_retries=None, retry_at_ms=deadline)
            message = (f"Waiting for model recovery ({display_error}). "
                       f"Retry {attempt} in {delay:g}s. Progress retained. No retry limit.")
        else:
            retry = ProviderRetryNotice(error=display_error, attempt=attempt,
                                        max_retries=max_retries, retry_at_ms=deadline)
            message = f"Request failed ({display_error}). Retrying in {delay:.3f}s. Attempt {attempt}/{max_retries}."
        recorder = getattr(self, "_record_provider_retry_scheduled", None)
        if callable(recorder):
            recorder(
                stage=stage,
                attempt=attempt,
                max_retries=max_retries,
                error=display_error,
            )
        self._emit_provider_runtime_notice(message=message, stage=stage, retry=retry)

    def _wait_for_retry_with_jitter(
        self,
        *,
        error: str,
        base_delay: float,
        stage: str,
        attempt: int,
        max_retries: int,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        cancel_source = cancel_source_from_agent(self)
        raise_if_cancel_requested(cancel_source)
        delay = base_delay + random.uniform(0, 0.5)
        self._emit_retry_notice(
            error=error,
            delay=delay,
            stage=stage,
            attempt=attempt,
            max_retries=max_retries,
            headers=headers,
        )
        sleep_with_cancel(delay, cancel_source)

    def _parse_sse_json_event(self, data_text: str, *, stage: str):
        try:
            return json.loads(data_text)
        except json.JSONDecodeError as exc:
            self._emit_provider_runtime_notice(
                message=f"Skipped malformed SSE event JSON: {exc}",
                stage=stage,
            )
            return None
