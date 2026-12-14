"""Request-level retries and SSE decoding for OpenAI-compatible Chat Completions."""
from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from src.providers.model_recovery import ModelRecovery, is_model_unavailable, model_error_status
from src.providers.openai_curl_transport import OpenAICurlTransport
from src.providers.openai_retry_policy import is_fatal_responses_failure_code
from src.providers.openai_transport_errors import OpenAIHttpError, OpenAITransportError
from src.providers.provider_errors import ProviderProtocolError
from src.providers.provider_runtime_events import ProviderRuntimeEventMixin
from src.providers.provider_stream_emit import ProviderStreamEmitMixin
from src.runtime_cancellation import sleep_with_cancel


def _raise_chat_error(event: dict[str, Any]) -> None:
    # A 200 stream may carry a provider failure before [DONE]. Check before
    # accepting any deltas or dispatching even a fully assembled tool call.
    error = event.get("error")
    if error is None and event.get("type") != "error":
        return
    if error is None:
        error = event
    if isinstance(error, str):
        error = {"message": error}
    elif not isinstance(error, dict):
        raise ProviderProtocolError(f"Chat Completions error: {error}")
    code = str(error.get("code") or error.get("type") or "").strip().lower()
    status = model_error_status(event)
    message = str(error.get("message") or code or "Chat Completions request failed")
    if not status:
        raise ProviderProtocolError(f"Chat Completions error ({code}): {message}" if code else message)
    raise OpenAIHttpError(status, message, provider_code=code, response_event_type="error")


class OpenAIChatTransport(ProviderStreamEmitMixin, OpenAICurlTransport, ProviderRuntimeEventMixin):
    def _post_json_with_retry(self, *, endpoint, url, headers, payload_json):
        def post_once(timeout):
            result = self._curl_post_json_once(
                url=url, headers=headers, payload_json=payload_json, timeout_sec=timeout,
            )
            if isinstance(result, dict):
                _raise_chat_error(result)
            return result

        return self._chat_request_with_retry(post_once, endpoint=endpoint, headers=headers)

    def _stream_chat_completions_with_retry(
        self, *, endpoint, url, headers, payload_json, stream_handler, thinking_stream_handler=None,
    ):
        def stream_once(timeout):
            return self._stream_chat_completions_once(
                url=url, headers=headers, payload_json=payload_json, timeout_sec=timeout,
                stream_handler=stream_handler, thinking_stream_handler=thinking_stream_handler,
            )

        return self._chat_request_with_retry(stream_once, endpoint=endpoint, headers=headers)

    def _chat_request_with_retry(self, request: Callable[[float], dict], *, endpoint, headers):
        # The caller owns the conversation and tool execution. Only resend this
        # serialized inference request, never re-enter the agent's turn loop.
        timeout = self.config.get("timeoutMs", 60000) / 1000
        max_retries, retry_delay = self._resolve_openai_chat_retry_policy()
        recovery = ModelRecovery()
        attempt = 0
        stage = "openai_chat_completions_retry"
        while True:
            try:
                return recovery.run(self, lambda: request(timeout), headers=headers)
            except (OpenAIHttpError, OpenAITransportError) as exc:
                retryable = isinstance(exc, OpenAITransportError) or (
                    (exc.status_code == 429 or exc.status_code >= 500)
                    and not is_fatal_responses_failure_code(exc.provider_code)
                )
                if attempt >= max_retries or not retryable:
                    raise self._chat_terminal_error(
                        endpoint=endpoint, error=exc, message=f"{endpoint}: {exc}",
                    ) from exc
                attempt += 1
                self._emit_retry_notice(
                    error=str(exc), delay=retry_delay, stage=stage, attempt=attempt,
                    max_retries=max_retries, headers=headers,
                )
                sleep_with_cancel(retry_delay, self._cancel_source())
                self._record_provider_retry_started(stage=stage, attempt=attempt)

    def _stream_chat_completions_once(self, *, url, headers, payload_json, timeout_sec, stream_handler, thinking_stream_handler=None):
        text_chunks: list[str] = []
        thinking_chunks: list[str] = []
        tool_calls_by_index: dict[int, dict] = {}
        debug_events: list[dict] = []
        usage: dict[str, Any] = {}
        saw_done = False
        emitted_web_search_signatures: set[str] = set()
        for data_text in self._curl_post_sse_data_lines(
            url=url,
            headers=headers,
            payload_json=payload_json,
            timeout_sec=timeout_sec,
        ):
            if not data_text:
                continue
            if data_text == "[DONE]":
                saw_done = True
                debug_events.append({"index": len(debug_events), "raw": "[DONE]"})
                continue
            event = self._parse_sse_json_event(data_text, stage="openai_chat_completions_stream_parse")
            debug_events.append(
                self._build_chat_sse_debug_event(
                    index=len(debug_events),
                    raw_data=data_text,
                    parsed_event=event,
                )
            )
            if not isinstance(event, dict):
                continue
            try:
                _raise_chat_error(event)
            except OpenAIHttpError as error:
                if is_model_unavailable(error):
                    # Reset only this failed attempt's provisional deltas. Earlier
                    # assistant messages and all committed tool results stay intact.
                    if text_chunks:
                        self._emit_stream_text(stream_handler, "", "")
                    if thinking_chunks:
                        self._emit_stream_thinking(thinking_stream_handler, "", "", "openai_chat")
                raise
            if isinstance(event.get("usage"), dict):
                usage = dict(event["usage"])
            for web_search_event in self._extract_native_web_search_events(event, source="event"):
                self._emit_native_web_search_notice_once(web_search_event, emitted_web_search_signatures)
            for choice in event.get("choices") if isinstance(event, dict) and isinstance(event.get("choices"), list) else []:
                delta = choice.get("delta") if isinstance(choice, dict) else None
                if not isinstance(delta, dict):
                    continue
                for web_search_event in self._extract_native_web_search_events(choice, source="choice"):
                    self._emit_native_web_search_notice_once(web_search_event, emitted_web_search_signatures)
                for web_search_event in self._extract_native_web_search_events(delta, source="delta"):
                    self._emit_native_web_search_notice_once(web_search_event, emitted_web_search_signatures)
                text = delta.get("content")
                if isinstance(text, str) and text:
                    text_chunks.append(text)
                    self._emit_stream_text(stream_handler, text, "".join(text_chunks))
                thinking_text = self._extract_chat_thinking_delta(delta)
                if thinking_text:
                    thinking_chunks.append(thinking_text)
                    self._emit_stream_thinking(
                        thinking_stream_handler,
                        thinking_text,
                        "".join(thinking_chunks),
                        "openai_chat",
                    )
                self._accumulate_chat_tool_call_delta(tool_calls_by_index, delta.get("tool_calls"))
        self._validate_chat_stream_completion(saw_done=saw_done)
        message: dict[str, Any] = {"role": "assistant", "content": "".join(text_chunks)}
        tool_calls = self._assembled_chat_tool_calls(tool_calls_by_index)
        if tool_calls:
            message["tool_calls"] = tool_calls
        self._attach_stream_thinking_to_message(message, "".join(thinking_chunks))
        self._write_chat_sse_debug_if_needed(
            url=url,
            payload_json=payload_json,
            events=debug_events,
            assembled_message=message,
        )
        result: dict[str, Any] = {"choices": [{"message": message}]}
        if usage:
            result["usage"] = usage
        return result

    def _attach_stream_thinking_to_message(self, message: dict[str, Any], thinking_text: str) -> None:
        _ = message, thinking_text

    def _validate_chat_stream_completion(self, *, saw_done: bool) -> None:
        _ = saw_done

    @staticmethod
    def _chat_terminal_error(*, endpoint: str, error: object, message: str) -> RuntimeError:
        _ = endpoint, error
        return RuntimeError(message)

    @classmethod
    def _extract_chat_thinking_delta(cls, delta: dict[str, Any]) -> str:
        for key in ("reasoning_content", "reasoning_text", "thinking_content", "thinking", "reasoning"):
            text = cls._chat_delta_text_value(delta.get(key))
            if text:
                return text
        return ""

    @classmethod
    def _chat_delta_text_value(cls, value: Any) -> str:
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            for key in ("delta", "text", "content", "reasoning_content", "thinking"):
                text = cls._chat_delta_text_value(value.get(key))
                if text:
                    return text
        if isinstance(value, list):
            return "".join(cls._chat_delta_text_value(item) for item in value)
        return ""

    def _extract_native_web_search_events(self, payload: dict[str, Any], *, source: str) -> list[dict[str, Any]]:
        if not isinstance(payload, dict):
            return []
        events: list[dict[str, Any]] = []
        for key in ("web_search", "web_search_call", "web_search_calls", "search_results", "references", "citations"):
            if key not in payload:
                continue
            events.append(self._build_native_web_search_event(source=source, key=key, value=payload.get(key)))
        annotations = payload.get("annotations")
        if self._annotations_include_web_citations(annotations):
            events.append(self._build_native_web_search_event(source=source, key="annotations", value=annotations))
        return events

    @staticmethod
    def _annotations_include_web_citations(value: Any) -> bool:
        if not isinstance(value, list):
            return False
        for item in value:
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("type") or "").strip().lower()
            if item_type in {"url_citation", "web_search", "web_search_result"}:
                return True
            if isinstance(item.get("url_citation"), dict):
                return True
        return False

    def _build_native_web_search_event(self, *, source: str, key: str, value: Any) -> dict[str, Any]:
        preview = self._native_web_search_preview(value)
        return {
            "event": "native_web_search",
            "source": str(source or ""),
            "key": str(key or ""),
            "preview": preview,
        }

    @staticmethod
    def _native_web_search_preview(value: Any, limit: int = 2000) -> str:
        try:
            text = json.dumps(value, ensure_ascii=False, sort_keys=True)
        except Exception:
            text = str(value)
        if len(text) <= limit:
            return text
        return text[: limit - 3] + "..."

    def _emit_native_web_search_notice_once(self, event: dict[str, Any], emitted_signatures: set[str]) -> None:
        signature = json.dumps(event, ensure_ascii=False, sort_keys=True)
        if signature in emitted_signatures:
            return
        emitted_signatures.add(signature)
        self._emit_provider_runtime_notice(
            message=json.dumps(event, ensure_ascii=False, sort_keys=True),
            stage="openai_chat_native_web_search",
        )

    @staticmethod
    def _accumulate_chat_tool_call_delta(tool_calls_by_index: dict[int, dict], tool_calls_delta: object) -> None:
        if not isinstance(tool_calls_delta, list):
            return
        for item in tool_calls_delta:
            if not isinstance(item, dict):
                continue
            try:
                index = int(item.get("index")) if item.get("index") is not None else len(tool_calls_by_index)
            except Exception:
                index = len(tool_calls_by_index)
            bucket = tool_calls_by_index.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
            if item.get("id"):
                bucket["id"] = str(item.get("id") or "")
            fn = item.get("function")
            if isinstance(fn, dict):
                bucket["function"]["name"] += str(fn.get("name") or "")
                bucket["function"]["arguments"] += str(fn.get("arguments") or "")

    @staticmethod
    def _assembled_chat_tool_calls(tool_calls_by_index: dict[int, dict]) -> list[dict]:
        calls = []
        for index in sorted(tool_calls_by_index):
            item = tool_calls_by_index[index]
            name = str((item.get("function") or {}).get("name") or "").strip()
            if name:
                calls.append(item)
        return calls

    def _resolve_openai_chat_retry_policy(self) -> tuple[int, float]:
        return (
            max(0, int(self.config.get("maxRetries", 3))),
            max(0.0, float(self.config.get("retryDelaySec", 1))),
        )
