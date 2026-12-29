"""Stdio-to-Streamable-HTTP MCP bridge backed by CurlHttpTransport."""
from __future__ import annotations

import json
import os
import sys
from typing import Any, TextIO

from src.mcp.bridge_endpoint import resolve_local_mcp_endpoint
from src.mcp.caller_context_headers import encode_caller_header_value
from src.mcp.oversized_reply import format_oversized_reply_message, resolve_positive_int_env
from src.mcp.stdio_bridge_recovery import default_reconnect_timeout_sec, post_with_recovery
from src.providers.curl_transport import CurlHttpError, CurlHttpTransport, CurlTransportError

DEFAULT_BRIDGE_TIMEOUT_SEC = 180.0
DEFAULT_BRIDGE_MAX_RESPONSE_BYTES = 16 * 1024 * 1024  # 16 MiB


class BridgeResponseTooLargeError(RuntimeError):
    """Raised when the remote MCP HTTP response exceeds the bridge size cap (non-retryable)."""


def default_bridge_max_response_bytes() -> int:
    return resolve_positive_int_env(
        "AGENTPARK_MCP_BRIDGE_MAX_RESPONSE_BYTES",
        DEFAULT_BRIDGE_MAX_RESPONSE_BYTES,
    )


def _is_response_size_limit_error(exc: CurlTransportError) -> bool:
    if getattr(exc, "curl_exit_code", None) == 63:
        return True
    text = str(exc or "").lower()
    return "exceeds size limit" in text or "maximum file size exceeded" in text


def build_bridge_headers(
    *,
    graph_id: str = "",
    node_id: str = "",
    agent_session_id: str = "",
    dispatch_id: str = "",
    session_id: str = "",
    extra_headers: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build Streamable HTTP headers carrying optional caller identity."""
    headers: dict[str, str] = {}
    if isinstance(extra_headers, dict):
        for key, value in extra_headers.items():
            if isinstance(key, str) and key.strip() and isinstance(value, str):
                headers[key.strip()] = value
    headers["Content-Type"] = "application/json"
    headers["Accept"] = "application/json, text/event-stream"
    encoded_graph = encode_caller_header_value(graph_id)
    if encoded_graph:
        headers["x-agentpark-graph-id"] = encoded_graph
    encoded_node = encode_caller_header_value(node_id)
    if encoded_node:
        headers["x-agentpark-node-id"] = encoded_node
    encoded_session = encode_caller_header_value(agent_session_id)
    if encoded_session:
        headers["x-agentpark-session-id"] = encoded_session
    encoded_dispatch = encode_caller_header_value(dispatch_id)
    if encoded_dispatch:
        headers["x-agentpark-dispatch-id"] = encoded_dispatch
    if session_id.strip():
        headers["mcp-session-id"] = session_id.strip()
    return headers


def extract_sse_json_messages(payload: str) -> list[str]:
    """Extract JSON-RPC frame payloads from an SSE response body."""
    frames: list[str] = []
    data_lines: list[str] = []
    for raw_line in str(payload or "").splitlines():
        line = raw_line.rstrip("\r")
        if not line:
            if data_lines:
                joined = "\n".join(data_lines).strip()
                if joined and joined != "[DONE]":
                    frames.append(joined)
                data_lines.clear()
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    if data_lines:
        joined = "\n".join(data_lines).strip()
        if joined and joined != "[DONE]":
            frames.append(joined)
    return frames


def _response_header(headers: dict[str, str], target: str) -> str:
    target_lower = target.lower()
    for key, value in (headers or {}).items():
        if str(key).lower() == target_lower:
            return str(value or "").strip()
    return ""


class StdioMcpBridge:
    """Forward newline-delimited JSON-RPC messages over CurlHttpTransport."""

    def __init__(
        self,
        *,
        endpoint: str | None = None,
        graph_id: str = "",
        node_id: str = "",
        agent_session_id: str = "",
        dispatch_id: str = "",
        extra_headers: dict[str, str] | None = None,
        allowed_tools: frozenset[str] | set[str] | tuple[str, ...] | list[str] | None = None,
        timeout_sec: float = DEFAULT_BRIDGE_TIMEOUT_SEC,
        reconnect_timeout_sec: float | None = None,
        max_response_bytes: int | None = None,
        transport: CurlHttpTransport | None = None,
    ) -> None:
        raw_endpoint = str(endpoint or resolve_local_mcp_endpoint()).strip()
        if raw_endpoint.endswith("/mcp"):
            raw_endpoint += "/"
        self.endpoint = raw_endpoint
        self._explicit_endpoint = endpoint is not None
        self.graph_id = str(graph_id or "").strip()
        self.node_id = str(node_id or "").strip()
        self.agent_session_id = str(agent_session_id or "").strip()
        self.dispatch_id = str(dispatch_id or "").strip()
        self.extra_headers = (
            {str(k).strip(): str(v) for k, v in extra_headers.items() if str(k).strip()}
            if isinstance(extra_headers, dict)
            else {}
        )
        self.allowed_tools = (
            frozenset(str(name).strip() for name in allowed_tools if str(name).strip())
            if allowed_tools is not None
            else None
        )
        self.timeout_sec = float(timeout_sec)
        self.reconnect_timeout_sec = (
            max(0.0, float(reconnect_timeout_sec))
            if reconnect_timeout_sec is not None
            else default_reconnect_timeout_sec()
        )
        if max_response_bytes is not None:
            if int(max_response_bytes) <= 0:
                raise ValueError("max_response_bytes must be a positive integer.")
            self.max_response_bytes = int(max_response_bytes)
        else:
            self.max_response_bytes = default_bridge_max_response_bytes()
        self.transport = transport or CurlHttpTransport()
        self.session_id = ""
        self._init_line = ""
        self._initialized_notification_line = ""

    def _filter_reply_payload(self, method: str, payload: Any) -> Any:
        if self.allowed_tools is None or method != "tools/list" or not isinstance(payload, dict):
            return payload
        result = payload.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
            return payload
        filtered = [
            tool for tool in result["tools"]
            if isinstance(tool, dict) and str(tool.get("name") or "").strip() in self.allowed_tools
        ]
        return {**payload, "result": {**result, "tools": filtered}}

    def forward_line(self, raw_line: str) -> list[str]:
        """Forward one JSON-RPC line to the remote `/mcp` HTTP endpoint."""
        line = str(raw_line or "").strip()
        if not line:
            return []
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            return [json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})]
        if not isinstance(message, dict):
            return [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Invalid JSON-RPC payload."},
                    }
                )
            ]
        request_id = message.get("id")
        has_id = "id" in message and request_id is not None
        method = str(message.get("method") or "").strip()
        if method == "server/discover":
            if not has_id:
                return []
            return [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32601, "message": f"Method not found: {method}"},
                    },
                    ensure_ascii=False,
                )
            ]
        if self.allowed_tools is not None and method == "tools/call":
            params = message.get("params") if isinstance(message.get("params"), dict) else {}
            tool_name = str(params.get("name") or "").strip()
            if tool_name not in self.allowed_tools:
                if not has_id:
                    return []
                return [
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "error": {"code": -32602, "message": f"Tool not enabled for this session: {tool_name}"},
                        },
                        ensure_ascii=False,
                    )
                ]
        if method == "initialize":
            self._init_line = line
        elif method == "notifications/initialized":
            self._initialized_notification_line = line

        try:
            response = post_with_recovery(
                self,
                line,
                method=method,
                request_id=request_id if has_id else None,
                extract_sse=extract_sse_json_messages,
                response_header=_response_header,
            )
        except BridgeResponseTooLargeError as exc:
            if not has_id:
                return []
            return [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32603, "message": str(exc)},
                    },
                    ensure_ascii=False,
                )
            ]
        except (CurlHttpError, CurlTransportError, Exception) as exc:
            if not has_id:
                return []
            return [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32603, "message": f"AgentPark MCP bridge error: {exc}"},
                    },
                    ensure_ascii=False,
                )
            ]

        session_header = _response_header(response.headers, "mcp-session-id")
        if session_header:
            self.session_id = session_header
        if response.status_code in {202, 204} or not response.content.strip():
            return []
        text = response.content.decode("utf-8", errors="replace").strip()
        content_type = _response_header(response.headers, "content-type").lower()
        try:
            if "text/event-stream" in content_type or text.startswith("data:") or "\ndata:" in text:
                frames = extract_sse_json_messages(text)
                return [
                    json.dumps(self._filter_reply_payload(method, json.loads(frame)), ensure_ascii=False)
                    for frame in frames
                ]
            parsed: Any = json.loads(text)
            return [json.dumps(self._filter_reply_payload(method, parsed), ensure_ascii=False)]
        except json.JSONDecodeError as exc:
            if not has_id:
                return []
            return [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32603, "message": f"AgentPark MCP bridge received invalid JSON: {exc}"},
                    },
                    ensure_ascii=False,
                )
            ]

    def _refresh_local_endpoint(self) -> None:
        if self._explicit_endpoint:
            return
        refreshed = str(resolve_local_mcp_endpoint()).strip()
        if refreshed.endswith("/mcp"):
            refreshed += "/"
        if refreshed:
            self.endpoint = refreshed

    def _send_once(self, line: str, *, session_id: str | None = None, timeout_sec: float | None = None):
        headers = build_bridge_headers(
            graph_id=self.graph_id,
            node_id=self.node_id,
            agent_session_id=self.agent_session_id,
            dispatch_id=self.dispatch_id,
            session_id=self.session_id if session_id is None else session_id,
            extra_headers=self.extra_headers,
        )
        try:
            response = self.transport.request(
                url=self.endpoint,
                method="POST",
                headers=headers,
                body=line.encode("utf-8"),
                timeout_sec=self.timeout_sec if timeout_sec is None else timeout_sec,
                max_response_bytes=self.max_response_bytes,
            )
        except CurlTransportError as exc:
            if _is_response_size_limit_error(exc):
                raise BridgeResponseTooLargeError(
                    format_oversized_reply_message(self.max_response_bytes)
                ) from exc
            raise
        if len(response.content) > self.max_response_bytes:
            raise BridgeResponseTooLargeError(
                format_oversized_reply_message(self.max_response_bytes)
            )
        response.raise_for_status()
        return response

    def serve(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> int:
        """Process JSON-RPC requests until EOF on stdin."""
        if stdin is None and hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8")
        if stdout is None and hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", newline="\n")
        if stdin is None and stdout is None and hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout
        for line in in_stream:
            for reply in self.forward_line(line):
                out_stream.write(reply + "\n")
                out_stream.flush()
        return 0


def main() -> int:
    timeout_raw = str(os.environ.get("AGENTPARK_MCP_TIMEOUT_SEC") or "").strip()
    timeout_sec = float(timeout_raw) if timeout_raw else DEFAULT_BRIDGE_TIMEOUT_SEC
    allowed_raw = str(os.environ.get("AGENTPARK_MCP_ALLOWED_TOOLS") or "").strip()
    allowed_tools = [item.strip() for item in allowed_raw.split(",") if item.strip()] if allowed_raw else None
    headers_raw = str(os.environ.get("AGENTPARK_MCP_HEADERS_JSON") or "").strip()
    extra_headers: dict[str, str] | None = None
    if headers_raw:
        parsed_headers = json.loads(headers_raw)
        if not isinstance(parsed_headers, dict):
            raise ValueError("AGENTPARK_MCP_HEADERS_JSON must be a JSON object.")
        extra_headers = {str(k): str(v) for k, v in parsed_headers.items()}
    explicit_url = str(os.environ.get("AGENTPARK_MCP_URL") or "").strip() or None
    bridge = StdioMcpBridge(
        endpoint=explicit_url,
        graph_id=str(os.environ.get("AGENTPARK_GRAPH_ID") or ""),
        node_id=str(os.environ.get("AGENTPARK_NODE_ID") or ""),
        agent_session_id=str(os.environ.get("AGENTPARK_SESSION_ID") or ""),
        dispatch_id=str(os.environ.get("AGENTPARK_DISPATCH_ID") or ""),
        extra_headers=extra_headers,
        allowed_tools=allowed_tools,
        timeout_sec=timeout_sec,
    )
    return bridge.serve()


if __name__ == "__main__":
    raise SystemExit(main())
