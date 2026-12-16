from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import Iterable
from typing import Any

from anyio import CancelScope, CapacityLimiter, create_task_group, to_thread
from fastapi import FastAPI
from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.responses import Response
from fastapi.responses import StreamingResponse

from src.cli_provider_runtime.http_transport import UpstreamHttpError
from src.cli_provider_runtime.http_transport import UpstreamTransportError
from src.cli_provider_runtime.http_transport import upstream_cancellation_scope
from src.cli_provider_runtime.responses_conversion import stream_failed
from src.runtime_cancellation import CancellationRequested

from .access_log import PublicGatewayAccessLog
from .access_log import failure_reason
from .service import PublicGatewayService
from .usage_stats import GatewayUsageAccumulator
from .usage_stats import PublicGatewayUsageStore
from .request_diagnostics import GatewayRequestDiagnostics, summarize_request_parameters
from .store import GatewayRouteError
from .realtime import register_realtime_routes


def register_public_gateway_routes(app: FastAPI, service: PublicGatewayService) -> None:
    access_log = PublicGatewayAccessLog(service.workspace_root)
    app.add_middleware(GatewayRequestDiagnostics, log=access_log, authorize=service.authorize)
    register_realtime_routes(app, service, access_log)
    usage_store = PublicGatewayUsageStore(service.workspace_root)
    # Queued admissions must leave worker capacity for active streams to finish.
    dispatch_limiter = CapacityLimiter(40)

    async def dispatch(request: Request, protocol: str, payload: dict[str, Any]):
        disconnected = threading.Event()

        async def watch_client():
            while (await request.receive())["type"] != "http.disconnect":
                pass
            disconnected.set()

        async with create_task_group() as group:
            group.start_soon(watch_client)
            try:
                with upstream_cancellation_scope(disconnected):
                    return await to_thread.run_sync(
                        _dispatch, request, service, protocol, payload, access_log, usage_store,
                        limiter=dispatch_limiter,
                    )
            finally:
                group.cancel_scope.cancel()

    @app.get("/v1/models")
    def list_models(request: Request):
        fields = request.state.gateway_fields
        request_id = fields["requestId"]
        started_at = request.state.gateway_started_at
        authorization = request.state.gateway_authorization
        if not authorization.allowed:
            access_log.record(
                "request_rejected",
                **fields,
                status=401,
                reason="invalid_endpoint_key",
                durationMs=_duration_ms(started_at),
            )
            unauthorized = _error("responses", 401, "Invalid or missing AgentPark Endpoint Key.")
            unauthorized.headers["x-request-id"] = request_id
            return unauthorized
        response = service.models(authorization.provider_id, authenticated=bool(authorization.key_id))
        access_log.record(
            "request_completed",
            **fields,
            status=200,
            modelCount=len(response.get("data", [])),
            durationMs=_duration_ms(started_at),
        )
        return JSONResponse(response, headers={"x-request-id": request_id, "Cache-Control": "private, no-store"})

    @app.post("/v1/responses")
    async def responses(request: Request, payload: dict[str, Any]):
        return await dispatch(request, "responses", payload)

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request, payload: dict[str, Any]):
        return await dispatch(request, "chat_completions", payload)

    @app.post("/v1/messages")
    async def messages(request: Request, payload: dict[str, Any]):
        return await dispatch(request, "messages", payload)

    @app.post("/v1/images/generations")
    async def images_generations(request: Request, payload: dict[str, Any]):
        return await dispatch(request, "images_generations", payload)

    @app.post("/v1/images/edits")
    async def images_edits(request: Request, payload: dict[str, Any]):
        return await dispatch(request, "images_edits", payload)


class _GatewayStreamingResponse(StreamingResponse):
    def __init__(self, content: Iterable[bytes], *, upstream: Iterable[bytes], **kwargs):
        super().__init__(content, **kwargs)
        self._upstream = upstream

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            close = getattr(self._upstream, "close", None)
            if close is not None:
                with CancelScope(shield=True):
                    await to_thread.run_sync(close)


def _dispatch(
    request: Request,
    service: PublicGatewayService,
    protocol: str,
    payload: dict[str, Any],
    access_log: PublicGatewayAccessLog,
    usage_store: PublicGatewayUsageStore,
):
    request_fields = request.state.gateway_fields
    request_id = request_fields["requestId"]
    started_at = request.state.gateway_started_at
    public_model = payload.get("model")
    request_fields.update(
        protocol=protocol,
        publicModel=public_model.strip()[:128] if isinstance(public_model, str) else None,
        stream=bool(payload.get("stream")),
    )
    authorization = request.state.gateway_authorization
    if not authorization.allowed:
        access_log.record(
            "request_rejected",
            **request_fields,
            status=401,
            reason="invalid_endpoint_key",
            durationMs=_duration_ms(started_at),
        )
        unauthorized = _error(protocol, 401, "Invalid or missing AgentPark Endpoint Key.")
        unauthorized.headers["x-request-id"] = request_id
        return unauthorized

    request_fields["requestParameters"] = summarize_request_parameters(payload)

    def on_route(route: dict[str, Any]) -> None:
        request_fields.update(route, stage="upstream")
        access_log.record("request_routed", **request_fields)

    try:
        result = service.dispatch(
            protocol, payload, provider_id=authorization.provider_id, on_route=on_route,
        )
        usage_accumulator = GatewayUsageAccumulator(protocol)
        headers = {"x-request-id": request_id}
        if result.stream is not None:
            access_log.record(
                "stream_started",
                **request_fields,
                status=result.status,
                contentType=result.content_type,
                durationMs=_duration_ms(started_at),
            )
            return _GatewayStreamingResponse(
                _guard_stream(
                    protocol,
                    result.stream,
                    access_log=access_log,
                    request_fields=request_fields,
                    started_at=started_at,
                    status=result.status,
                    usage_accumulator=usage_accumulator,
                    usage_store=usage_store,
                ),
                upstream=result.stream,
                status_code=result.status,
                media_type=result.content_type,
                headers={**headers, "Cache-Control": "no-cache"},
            )
        usage_accumulator.consume_json(result.json_body)
        if 200 <= result.status < 300:
            _record_usage(
                usage_store,
                usage_accumulator,
                access_log=access_log,
                request_fields=request_fields,
                protocol=protocol,
            )
        access_log.record(
            "request_completed" if 200 <= result.status < 300 else "request_failed",
            **request_fields,
            status=result.status,
            contentType=result.content_type,
            durationMs=_duration_ms(started_at),
        )
        return JSONResponse(
            result.json_body,
            status_code=result.status,
            media_type=result.content_type,
            headers=headers,
        )
    except UpstreamHttpError as exc:
        access_log.record(
            "request_failed",
            **request_fields,
            status=exc.status,
            errorType=type(exc).__name__,
            reason="upstream_http_error",
            durationMs=_duration_ms(started_at),
        )
        return Response(
            content=exc.body,
            status_code=exc.status,
            media_type=exc.headers.get("content-type", "application/json"),
            headers={**exc.retry_headers, "x-request-id": request_id},
        )
    except CancellationRequested:
        access_log.record("request_cancelled", **request_fields, status=499,
                          reason="operation_cancelled", durationMs=_duration_ms(started_at))
        return Response(status_code=499, headers={"x-request-id": request_id})
    except UpstreamTransportError as exc:
        return _logged_error(access_log, request_fields, started_at, protocol, 502, exc)
    except GatewayRouteError as exc:
        return _logged_error(access_log, request_fields, started_at, protocol, exc.status, exc)
    except KeyError as exc:
        return _logged_error(access_log, request_fields, started_at, protocol, 404, exc)
    except ValueError as exc:
        return _logged_error(access_log, request_fields, started_at, protocol, 400, exc)
    except RuntimeError as exc:
        return _logged_error(access_log, request_fields, started_at, protocol, 503, exc)
    except Exception as exc:
        return _logged_error(access_log, request_fields, started_at, protocol, 500, exc)


def _guard_stream(
    protocol: str,
    stream: Iterable[bytes],
    *,
    access_log: PublicGatewayAccessLog,
    request_fields: dict[str, Any],
    started_at: float,
    status: int,
    usage_accumulator: GatewayUsageAccumulator,
    usage_store: PublicGatewayUsageStore,
) -> Iterable[bytes]:
    try:
        for chunk in stream:
            usage_accumulator.consume_stream_chunk(chunk)
            diagnostics = usage_accumulator.upstream_stream_error
            if diagnostics is not None and "upstreamStreamError" not in request_fields:
                request_fields["upstreamStreamError"] = diagnostics
                access_log.record(
                    "stream_error_event",
                    **request_fields,
                    status=status,
                    reason="upstream_stream_error",
                    durationMs=_duration_ms(started_at),
                )
            yield chunk
        usage_accumulator.finish_stream()
    except Exception as exc:
        access_log.record(
            "stream_failed",
            **request_fields,
            status=status,
            errorType=type(exc).__name__,
            reason=failure_reason(exc, "stream"),
            durationMs=_duration_ms(started_at),
        )
        message = f"{type(exc).__name__}: {exc}"
        if protocol == "responses":
            yield stream_failed(f"resp_agentpark_{uuid.uuid4().hex}", message)
            return
        if protocol == "messages":
            payload = {
                "type": "error",
                "error": {"type": "agentpark_gateway_error", "message": message},
            }
            yield _sse("error", payload)
            return
        payload = {
            "error": {
                "message": message,
                "type": "agentpark_gateway_error",
            }
        }
        yield f"data: {_json(payload)}\n\ndata: [DONE]\n\n".encode("utf-8")
    else:
        stream_failure = usage_accumulator.stream_failure()
        if usage_accumulator.upstream_stream_error is not None:
            request_fields["upstreamStreamError"] = usage_accumulator.upstream_stream_error
        if 200 <= status < 300 and stream_failure is None:
            _record_usage(
                usage_store,
                usage_accumulator,
                access_log=access_log,
                request_fields=request_fields,
                protocol=protocol,
            )
        access_log.record(
            "stream_completed" if 200 <= status < 300 and stream_failure is None else "stream_failed",
            **request_fields,
            status=status,
            reason=stream_failure,
            durationMs=_duration_ms(started_at),
        )


def _record_usage(
    usage_store: PublicGatewayUsageStore,
    accumulator: GatewayUsageAccumulator,
    *,
    access_log: PublicGatewayAccessLog,
    request_fields: dict[str, Any],
    protocol: str,
) -> None:
    accumulator.record_provider_pressure(request_fields["providerId"])
    try:
        usage_store.record_completed(
            request_id=str(request_fields["requestId"]),
            client_ip=str(request_fields.get("clientIp") or ""),
            key_name=request_fields["keyName"],
            key_id=request_fields["keyId"],
            account_provider=request_fields.get("accountProvider"),
            account_id=request_fields.get("resolvedAccountId"),
            model_id=str(request_fields.get("publicModel") or ""),
            protocol=protocol,
            usage=accumulator.usage(),
        )
    except Exception as exc:
        access_log.record(
            "usage_record_failed",
            **request_fields,
            errorType=type(exc).__name__,
            reason="usage_write_error",
        )


def _logged_error(
    access_log: PublicGatewayAccessLog,
    request_fields: dict[str, Any],
    started_at: float,
    protocol: str,
    status: int,
    exc: Exception,
) -> JSONResponse:
    message = _exception_message(exc)
    access_log.record(
        "request_failed",
        **request_fields,
        status=status,
        errorType=type(exc).__name__,
        reason=failure_reason(exc, request_fields["stage"]),
        durationMs=_duration_ms(started_at),
    )
    response = _error(protocol, status, message)
    response.headers["x-request-id"] = str(request_fields["requestId"])
    return response


def _duration_ms(started_at: float) -> int:
    return max(0, round((time.perf_counter() - started_at) * 1000))


def _error(protocol: str, status: int, message: str) -> JSONResponse:
    if protocol == "messages":
        payload = {
            "type": "error",
            "error": {"type": "agentpark_gateway_error", "message": str(message)},
        }
    else:
        payload = {
            "error": {
                "message": str(message),
                "type": "agentpark_gateway_error",
                "code": status,
            }
        }
    return JSONResponse(payload, status_code=status)


def _exception_message(exc: Exception) -> str:
    if exc.args:
        return str(exc.args[0])
    return str(exc)


def _sse(event: str, payload: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {_json(payload)}\n\n".encode("utf-8")


def _json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


__all__ = ["register_public_gateway_routes"]
