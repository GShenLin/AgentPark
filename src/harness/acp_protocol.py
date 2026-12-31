"""ACP v2-first protocol negotiation and v1/v2 wire normalization helpers.

No target-name hardcoding is allowed here: protocol version selection is driven
purely by the JSON-RPC `initialize` handshake and server-advertised capabilities.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .acp_client import AcpRemoteError

ACP_PROTOCOL_V1 = 1
ACP_PROTOCOL_V2 = 2
SUPPORTED_ACP_VERSIONS = frozenset({ACP_PROTOCOL_V1, ACP_PROTOCOL_V2})

_RETRYABLE_NEGOTIATION_ERROR_CODES = frozenset({-32022, -32602, -32600})


@dataclass(frozen=True)
class AcpNegotiatedProtocol:
    protocol_version: int
    raw_response: dict[str, Any]
    capabilities: dict[str, Any]
    prompt_capabilities: dict[str, bool]
    mcp_capabilities: dict[str, bool]
    steering_supported: bool
    tool_call_cancel_supported: bool = False
    tool_call_cancel_reason_supported: bool = False


def build_v2_client_capabilities(v1_client_capabilities: dict[str, Any] | None) -> dict[str, Any]:
    """Derive ACP v2 `capabilities` from a client capability dict (dropping v1-only fs/terminal)."""
    if not isinstance(v1_client_capabilities, dict):
        return {}
    caps: dict[str, Any] = {}
    elicitation = v1_client_capabilities.get("elicitation")
    if isinstance(elicitation, dict) and elicitation:
        caps["elicitation"] = dict(elicitation)
    auth = v1_client_capabilities.get("auth")
    if isinstance(auth, dict) and auth:
        caps["auth"] = dict(auth)
    meta = v1_client_capabilities.get("_meta")
    if isinstance(meta, dict) and meta:
        caps["_meta"] = dict(meta)
    return caps


def build_dual_initialize_params(
    *,
    client_capabilities: dict[str, Any] | None = None,
    client_name: str = "AgentPark",
    client_version: str = "1",
) -> dict[str, Any]:
    """Build v2-first `initialize` params that also preserve v1 client capabilities on silent downgrade."""
    v1_caps = dict(client_capabilities) if isinstance(client_capabilities, dict) else {}
    v2_caps = build_v2_client_capabilities(v1_caps)
    info = {"name": client_name, "version": client_version}
    return {
        "protocolVersion": ACP_PROTOCOL_V2,
        "info": dict(info),
        "capabilities": v2_caps,
        "clientInfo": dict(info),
        "clientCapabilities": v1_caps,
    }


def build_pure_v2_initialize_params(
    *,
    client_capabilities: dict[str, Any] | None = None,
    client_name: str = "AgentPark",
    client_version: str = "1",
) -> dict[str, Any]:
    """Build strict ACP v2 `initialize` params without v1-only keys."""
    return {
        "protocolVersion": ACP_PROTOCOL_V2,
        "info": {"name": client_name, "version": client_version},
        "capabilities": build_v2_client_capabilities(client_capabilities),
    }


def build_pure_v1_initialize_params(
    *,
    client_capabilities: dict[str, Any] | None = None,
    client_name: str = "AgentPark",
    client_version: str = "1",
) -> dict[str, Any]:
    """Build strict ACP v1 `initialize` params."""
    v1_caps = dict(client_capabilities) if isinstance(client_capabilities, dict) else {}
    return {
        "protocolVersion": ACP_PROTOCOL_V1,
        "clientCapabilities": v1_caps,
        "clientInfo": {"name": client_name, "version": client_version},
    }


def extract_agent_capabilities(protocol_version: int, initialize_response: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(initialize_response, dict):
        return {}
    if protocol_version >= ACP_PROTOCOL_V2:
        caps = initialize_response.get("capabilities")
        if isinstance(caps, dict):
            return dict(caps)
        legacy = initialize_response.get("agentCapabilities")
        return dict(legacy) if isinstance(legacy, dict) else {}
    caps = initialize_response.get("agentCapabilities")
    if isinstance(caps, dict):
        return dict(caps)
    v2_caps = initialize_response.get("capabilities")
    return dict(v2_caps) if isinstance(v2_caps, dict) else {}


def extract_prompt_capabilities(protocol_version: int, capabilities: dict[str, Any] | None) -> dict[str, bool]:
    caps = capabilities if isinstance(capabilities, dict) else {}
    if protocol_version >= ACP_PROTOCOL_V2:
        session = caps.get("session")
        prompt = session.get("prompt") if isinstance(session, dict) else None
        if isinstance(prompt, dict):
            return {
                "image": prompt.get("image") is not None and prompt.get("image") is not False,
                "audio": prompt.get("audio") is not None and prompt.get("audio") is not False,
                "embeddedContext": (
                    prompt.get("embeddedContext") is not None
                    and prompt.get("embeddedContext") is not False
                ),
            }
    raw = caps.get("promptCapabilities")
    if isinstance(raw, dict):
        return {
            "image": bool(raw.get("image")),
            "audio": bool(raw.get("audio")),
            "embeddedContext": bool(raw.get("embeddedContext")),
        }
    return {"image": False, "audio": False, "embeddedContext": False}


def extract_mcp_capabilities(protocol_version: int, capabilities: dict[str, Any] | None) -> dict[str, bool]:
    caps = capabilities if isinstance(capabilities, dict) else {}
    if protocol_version >= ACP_PROTOCOL_V2:
        session = caps.get("session")
        mcp = session.get("mcp") if isinstance(session, dict) else None
        if isinstance(mcp, dict):
            return {
                "stdio": mcp.get("stdio") is not None and mcp.get("stdio") is not False,
                "http": mcp.get("http") is not None and mcp.get("http") is not False,
                "sse": False,
            }
        # In ACP v2 stdio MCP is baseline when omitted.
        return {"stdio": True, "http": False, "sse": False}
    raw = caps.get("mcpCapabilities")
    if isinstance(raw, dict):
        return {
            "stdio": True,
            "http": bool(raw.get("http")),
            "sse": bool(raw.get("sse")),
        }
    return {"stdio": True, "http": False, "sse": False}


def supports_session_list(protocol_version: int, capabilities: dict[str, Any] | None) -> bool:
    if protocol_version >= ACP_PROTOCOL_V2:
        return True
    caps = capabilities if isinstance(capabilities, dict) else {}
    sessions = caps.get("sessionCapabilities")
    return isinstance(sessions, dict) and "list" in sessions


def supports_session_fork(protocol_version: int, capabilities: dict[str, Any] | None) -> bool:
    caps = capabilities if isinstance(capabilities, dict) else {}
    if protocol_version >= ACP_PROTOCOL_V2:
        session = caps.get("session")
        return isinstance(session, dict) and session.get("fork") is not None and session.get("fork") is not False
    sessions = caps.get("sessionCapabilities")
    return isinstance(sessions, dict) and "fork" in sessions


def supports_session_resume(protocol_version: int, capabilities: dict[str, Any] | None) -> bool:
    if protocol_version >= ACP_PROTOCOL_V2:
        return True
    caps = capabilities if isinstance(capabilities, dict) else {}
    sessions = caps.get("sessionCapabilities")
    return isinstance(sessions, dict) and "resume" in sessions


def supports_session_load(protocol_version: int, capabilities: dict[str, Any] | None) -> bool:
    if protocol_version >= ACP_PROTOCOL_V2:
        return False
    caps = capabilities if isinstance(capabilities, dict) else {}
    return caps.get("loadSession") is True


def supports_session_close(protocol_version: int, capabilities: dict[str, Any] | None) -> bool:
    if protocol_version >= ACP_PROTOCOL_V2:
        return True
    caps = capabilities if isinstance(capabilities, dict) else {}
    sessions = caps.get("sessionCapabilities")
    return isinstance(sessions, dict) and "close" in sessions


def supports_steering_meta(initialize_response: dict[str, Any]) -> bool:
    if not isinstance(initialize_response, dict):
        return False
    meta = initialize_response.get("_meta")
    if not isinstance(meta, dict):
        return False
    steering = meta.get("steering")
    return isinstance(steering, dict) and steering.get("supported") is True


def supports_session_read_meta(initialize_response: dict[str, Any]) -> bool:
    if not isinstance(initialize_response, dict):
        return False
    meta = initialize_response.get("_meta")
    if not isinstance(meta, dict):
        return False
    session_read = meta.get("sessionRead")
    return isinstance(session_read, dict) and session_read.get("supported") is True


def supports_tool_call_cancel_meta(initialize_response: dict[str, Any]) -> bool:
    if not isinstance(initialize_response, dict):
        return False
    meta = initialize_response.get("_meta")
    if not isinstance(meta, dict):
        return False
    cancel = meta.get("toolCallCancel")
    return isinstance(cancel, dict) and cancel.get("supported") is True


def supports_tool_call_cancel_reason_meta(initialize_response: dict[str, Any]) -> bool:
    if not isinstance(initialize_response, dict):
        return False
    meta = initialize_response.get("_meta")
    if not isinstance(meta, dict):
        return False
    cancel = meta.get("toolCallCancel")
    return isinstance(cancel, dict) and cancel.get("supported") is True and cancel.get("reason") is True


def normalize_initialize_response(response: dict[str, Any]) -> AcpNegotiatedProtocol:
    if not isinstance(response, dict):
        raise ValueError("ACP initialize result must be an object.")
    version = response.get("protocolVersion")
    if type(version) is not int or version not in SUPPORTED_ACP_VERSIONS:
        raise ValueError(
            f"Unsupported ACP protocol version {version!r}; supported versions: {sorted(SUPPORTED_ACP_VERSIONS)}."
        )
    if version == ACP_PROTOCOL_V1 and "agentCapabilities" in response and not isinstance(response["agentCapabilities"], dict):
        raise ValueError("ACP v1 agentCapabilities must be an object.")
    if version >= ACP_PROTOCOL_V2 and "capabilities" in response and response["capabilities"] is not None and not isinstance(response["capabilities"], dict):
        raise ValueError("ACP v2 capabilities must be an object.")
    capabilities = extract_agent_capabilities(version, response)
    normalized = dict(response)
    normalized["protocolVersion"] = version
    normalized["agentCapabilities"] = capabilities
    normalized["capabilities"] = capabilities
    return AcpNegotiatedProtocol(
        protocol_version=version,
        raw_response=normalized,
        capabilities=capabilities,
        prompt_capabilities=extract_prompt_capabilities(version, capabilities),
        mcp_capabilities=extract_mcp_capabilities(version, capabilities),
        steering_supported=supports_steering_meta(response),
        tool_call_cancel_supported=(version >= ACP_PROTOCOL_V2) or supports_tool_call_cancel_meta(response),
        tool_call_cancel_reason_supported=supports_tool_call_cancel_reason_meta(response),
    )


def negotiate_initialize(
    send_request: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    client_capabilities: dict[str, Any] | None = None,
    client_name: str = "AgentPark",
    client_version: str = "1",
) -> AcpNegotiatedProtocol:
    """Negotiate ACP v2 first with automatic fallback to ACP v1.

    Strategy:
    1. Send v2-first dual-compatible params (`protocolVersion: 2`, `info`, `capabilities`,
       plus `clientInfo`, `clientCapabilities`) so v2 servers negotiate v2 in 1 round-trip
       while silent-downgrade v1 servers still receive v1 client capabilities.
    2. If rejected with `-32602` (e.g., a strict v2 server disallowing extra keys), retry
       with pure v2 params (`protocolVersion: 2`, `info`, `capabilities`).
    3. If rejected with `-32022` / `-32602` / `-32600` (e.g., a strict v1 server rejecting
       `protocolVersion: 2`), retry with pure v1 params (`protocolVersion: 1`, `clientInfo`,
       `clientCapabilities`).
    """
    dual_params = build_dual_initialize_params(
        client_capabilities=client_capabilities,
        client_name=client_name,
        client_version=client_version,
    )
    try:
        response = send_request(dual_params)
        return normalize_initialize_response(response)
    except AcpRemoteError as exc:
        if exc.code not in _RETRYABLE_NEGOTIATION_ERROR_CODES:
            raise
        if exc.code == -32602:
            pure_v2 = build_pure_v2_initialize_params(
                client_capabilities=client_capabilities,
                client_name=client_name,
                client_version=client_version,
            )
            try:
                response = send_request(pure_v2)
                return normalize_initialize_response(response)
            except AcpRemoteError as v2_exc:
                if v2_exc.code not in _RETRYABLE_NEGOTIATION_ERROR_CODES:
                    raise

    pure_v1 = build_pure_v1_initialize_params(
        client_capabilities=client_capabilities,
        client_name=client_name,
        client_version=client_version,
    )
    response = send_request(pure_v1)
    return normalize_initialize_response(response)


def build_set_config_option_params(
    *,
    protocol_version: int,
    session_id: str,
    config_id: str,
    value: object,
    option_kind: str = "select",
) -> dict[str, Any]:
    if protocol_version >= ACP_PROTOCOL_V2:
        wire_type = "boolean" if option_kind == "boolean" or isinstance(value, bool) else "id"
        return {
            "sessionId": session_id,
            "configId": config_id,
            "type": wire_type,
            "value": value,
        }
    return {
        "sessionId": session_id,
        "configId": config_id,
        "value": value,
    }
