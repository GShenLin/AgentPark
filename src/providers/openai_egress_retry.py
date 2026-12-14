"""Recover overloads and connection failures through participating devices."""
from typing import Any

from src.egress_contracts import overload_trigger
from src.providers.curl_types import connection_failure_trigger
from src.providers.model_recovery import is_model_unavailable
from src.providers.network_recovery import can_resume_unsent, prefer_egress
from src.providers.responses_stream_recovery import tools_were_started
from src.runtime_cancellation import CancellationRequested

from .openai_transport_errors import OpenAIHttpError, OpenAITransportError


class OpenAIRequestRoute:
    """Defer overload failover to the next scheduled inference attempt."""

    def __init__(self, route: Any, url: str):
        self.route = route
        self.url = url
        self._pending: tuple[OpenAIHttpError, bool, bool] | None = None

    def attempt(self, runtime, execute, *, wait_on_overload=True, item_event_handler=None,
                output_started=False, stream=False):
        if self._pending is not None:
            error, safe, supported = self._pending
            self._pending = None
            routed = retry_openai_egress(
                self.route, self.url, error, safe=safe, execute=execute,
                cancel_source=runtime._cancel_source(), supported_transport=supported,
                wait_on_overload=True,
            )
            if routed is not None:
                return routed
        try:
            with prefer_egress(self.route.origin is not None):
                return execute()
        except (OpenAIHttpError, OpenAITransportError) as exc:
            if tools_were_started(item_event_handler):
                raise
            safe = not (output_started or exc.output_started or runtime._quota_error_non_retryable(str(exc)))
            supported = not stream or getattr(runtime, "_responses_last_transport", "") != "websocket"
            if wait_on_overload and isinstance(exc, OpenAIHttpError):
                if self.route.origin is not None and is_model_unavailable(exc):
                    self._pending = (exc, safe, supported)
                raise
            routed = retry_openai_egress(
                self.route, self.url, exc, safe=safe, execute=execute,
                cancel_source=runtime._cancel_source(), supported_transport=supported,
                wait_on_overload=wait_on_overload,
            )
            if routed is None:
                raise
            return routed


def retry_openai_egress(route: Any, url, error, *, safe, execute, cancel_source, supported_transport=True,
                        wait_on_overload=False):
    if isinstance(error, OpenAIHttpError) and not error.retry_advice.allows_immediate_replay:
        return None
    trigger = (overload_trigger(error.status_code, error.provider_code)
               if isinstance(error, OpenAIHttpError) else connection_failure_trigger(error))
    if trigger is None:
        return None
    next_peer = False
    while True:
        attempt = route.start(url, trigger, safe=safe and not error.output_started, cancel_source=cancel_source,
                              supported_transport=supported_transport, next_peer=next_peer)
        if attempt is None:
            if safe and supported_transport and route.origin is not None and can_resume_unsent(error):
                return execute()
            if next_peer:
                raise error
            return None
        outcome = "failed"
        try:
            with attempt.activate():
                result = execute()
            outcome = "completed"
            return result
        except (OpenAIHttpError, OpenAITransportError) as exc:
            trigger = (overload_trigger(exc.status_code, exc.provider_code)
                       if isinstance(exc, OpenAIHttpError) else connection_failure_trigger(exc))
            if isinstance(exc, OpenAIHttpError) and trigger and wait_on_overload:
                # The caller owns the wait even if a network retry reached a busy model.
                outcome = "upstream_overloaded"
                raise
            if (exc.output_started or trigger is None or
                    isinstance(exc, OpenAIHttpError) and not exc.retry_advice.allows_immediate_replay):
                outcome = "delivery_unknown" if isinstance(exc, OpenAITransportError) else "failed"
                raise
            outcome = "connection_failed" if isinstance(exc, OpenAITransportError) else "upstream_overloaded"
            error, next_peer = exc, True
        except CancellationRequested:
            outcome = "cancelled"
            raise
        finally:
            attempt.finish(outcome)
