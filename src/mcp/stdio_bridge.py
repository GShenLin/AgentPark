"""Stdio-to-Streamable-HTTP MCP bridge backed by CurlHttpTransport."""
from __future__ import annotations

import json
import os
import sys
from typing import Any, TextIO

from src.mcp.bridge_endpoint import resolve_local_mcp_endpoint
from src.mcp.caller_context_headers import encode_caller_header_value
from src.providers.curl_transport import CurlHttpError, CurlHttpTransport, CurlTransportError

DEFAULT_BRIDGE_TIMEOUT_SEC = 180.0


def build_bridge_headers(
    *,
    graph_id: str = "",
    node_id: str = "",
    session_id: str = "",
) -> dict[str, str]:
    """Build Streamable HTTP headers carrying optional caller identity."""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    encoded_graph = encode_caller_header_value(graph_id)
    if encoded_graph:
        headers["x-agentpark-graph-id"] = encoded_graph
    encoded_node = encode_caller_header_value(node_id)
    if encoded_node:
        headers["x-agentpark-node-id"] = encoded_node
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
        timeout_sec: float = DEFAULT_BRIDGE_TIMEOUT_SEC,
        transport: CurlHttpTransport | None = None,
    ) -> None:
        self.endpoint = str(endpoint or resolve_local_mcp_endpoint()).strip()
        self.graph_id = str(graph_id or "").strip()
        self.node_id = str(node_id or "").strip()
        self.timeout_sec = float(timeout_sec)
        self.transport = transport or CurlHttpTransport()
        self.session_id = ""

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
        headers = build_bridge_headers(
            graph_id=self.graph_id,
            node_id=self.node_id,
            session_id=self.session_id,
        )
        try:
            response = self.transport.request(
                url=self.endpoint,
                method="POST",
                headers=headers,
                body=line.encode("utf-8"),
                timeout_sec=self.timeout_sec,
            )
            response.raise_for_status()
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
        if "text/event-stream" in content_type or text.startswith("data:") or "\ndata:" in text:
            frames = extract_sse_json_messages(text)
            return [json.dumps(json.loads(frame), ensure_ascii=False) for frame in frames]
        parsed: Any = json.loads(text)
        return [json.dumps(parsed, ensure_ascii=False)]

    def serve(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> int:
        """Process JSON-RPC requests until EOF on stdin."""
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
    bridge = StdioMcpBridge(
        endpoint=resolve_local_mcp_endpoint(),
        graph_id=str(os.environ.get("AGENTPARK_GRAPH_ID") or ""),
        node_id=str(os.environ.get("AGENTPARK_NODE_ID") or ""),
        timeout_sec=timeout_sec,
    )
    return bridge.serve()


if __name__ == "__main__":
    raise SystemExit(main())
