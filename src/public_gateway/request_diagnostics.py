"""Trace gateway requests from ASGI ingress through response delivery."""

import time

from fastapi import Request
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders

from .access_log import new_request_id, request_fields


class GatewayRequestDiagnostics:
    def __init__(self, app, *, log, authorize):
        self.app = app
        self.log = log
        self.authorize = authorize

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith("/v1/"):
            await self.app(scope, receive, send)
            return

        started_at = time.perf_counter()
        request = Request(scope)
        request_id = new_request_id()
        fields = request_fields(request, request_id)
        request.state.gateway_fields = fields
        request.state.gateway_started_at = started_at
        disconnected = False
        delivered = False
        status = None
        handled = False

        def record(event, **extra):
            self.log.record(
                event, **fields, **extra,
                durationMs=round((time.perf_counter() - started_at) * 1000),
            )

        async def observe_receive():
            nonlocal disconnected
            message = await receive()
            if message["type"] == "http.disconnect":
                disconnected = True
            return message

        async def observe_send(message):
            nonlocal disconnected, delivered, handled, status
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                handled = headers.get("x-request-id") == request_id
                headers["x-request-id"] = request_id
                status = message["status"]
            try:
                await send(message)
            except OSError:
                disconnected = True
                raise
            if message["type"] == "http.response.body" and not message.get("more_body"):
                delivered = not disconnected

        try:
            authorization = await run_in_threadpool(
                self.authorize, request.headers.get("authorization", ""), request.headers.get("x-api-key", ""),
            )
            if scope.get("agentpark.model_peer") and not authorization.key_id:
                from .service import GatewayAuthorization
                authorization = GatewayAuthorization(False)
            request.state.gateway_authorization = authorization
            fields.update(keyId=authorization.key_id, keyName=authorization.key_name,
                          assignedProviderId=authorization.provider_id, stage="gateway")
            record("request_received")
            await self.app(scope, observe_receive, observe_send)
        except Exception as exc:
            if not disconnected:
                record("request_failed", status=status or 500,
                       reason="gateway_exception", errorType=type(exc).__name__)
            raise
        else:
            if not handled and not disconnected:
                record("request_rejected" if status is None or status >= 400 else "request_completed",
                       status=status, reason="rejected_before_dispatch" if status is None or status >= 400 else None)
        finally:
            if disconnected and not delivered:
                record("client_disconnected", status=status, reason="client_disconnected")


# Only fixed, non-content fields may contribute literal values to the log.
_SCALAR_PARAMETERS = {
    "stream": (bool,),
    "store": (bool,),
    "parallel_tool_calls": (bool,),
    "temperature": (int, float),
    "top_p": (int, float),
    "top_k": (int,),
    "max_tokens": (int,),
    "max_output_tokens": (int,),
    "max_completion_tokens": (int,),
    "n": (int,),
}
_STRUCTURAL_PARAMETERS = (
    "model", "input", "messages", "instructions", "system", "tools", "tool_choice",
    "reasoning", "text", "response_format", "stream_options", "prompt", "images", "mask",
)
_VALUE_TYPES = {
    type(None): "null", bool: "boolean", int: "number", float: "number", str: "string",
    list: "array", dict: "object",
}


def summarize_request_parameters(payload: dict) -> dict:
    result = {}
    for field, allowed_types in _SCALAR_PARAMETERS.items():
        if field in payload:
            value = payload[field]
            if type(value) in allowed_types and abs(value) <= 1_000_000_000:
                result[field] = value
            else:
                result[field] = {"type": _VALUE_TYPES[type(value)], "valueOmitted": True}
    for field in _STRUCTURAL_PARAMETERS:
        if field in payload:
            value = payload[field]
            shape = {"type": _VALUE_TYPES[type(value)]}
            if isinstance(value, (list, dict)):
                shape["count"] = len(value)
            result[field] = shape
    return result
