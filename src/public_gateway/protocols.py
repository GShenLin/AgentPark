"""Public protocol capabilities, independent of conversational wire adapters."""
from typing import Any

from src.cli_provider_runtime.provider_adapter import provider_protocol
from src.provider_auth.credentials import uses_openai_oauth
from src.voice_settings import VOICE_MODEL, supports_openai_voice


CHAT_PROTOCOLS = ("responses", "chat_completions", "messages")
IMAGE_PROTOCOLS = ("images_generations", "images_edits")
REALTIME_PROTOCOL = "realtime_calls"
PROTOCOLS = (*CHAT_PROTOCOLS, *IMAGE_PROTOCOLS, REALTIME_PROTOCOL)


def supports_realtime_calls(config: dict[str, Any]) -> bool:
    return supports_openai_voice(config) and uses_openai_oauth(config)


def supported_protocols(config: dict[str, Any]) -> tuple[str, ...]:
    modes = config.get("supportmode", [])
    protocols: tuple[str, ...] = ()
    if "chat" in modes:
        provider_protocol(config)
        protocols = CHAT_PROTOCOLS
    # Other image providers have different wire contracts; do not advertise
    # Images API support merely because they can generate images.
    if "image_generation" in modes and config.get("type") == "openai":
        protocols += IMAGE_PROTOCOLS
    if supports_realtime_calls(config):
        protocols += (REALTIME_PROTOCOL,)
    return protocols


def provider_descriptor(provider_id: str, config: dict[str, Any]) -> dict[str, Any] | None:
    protocols = supported_protocols(config)
    if not protocols:
        return None
    # The editor preselects all ordinary protocols for each new group. Realtime
    # is a separate, opt-in route with a fixed upstream model and no text test.
    ordinary = [protocol for protocol in protocols if protocol != REALTIME_PROTOCOL]
    if not ordinary:
        protocol = REALTIME_PROTOCOL
    else:
        protocol = "images" if ordinary[0] == "images_generations" else provider_protocol(config)
    return {
        "id": provider_id,
        "model": str(config.get("model") or ""),
        "protocol": protocol,
        "protocols": ordinary,
        **({"realtimeModel": VOICE_MODEL} if REALTIME_PROTOCOL in protocols else {}),
        "authProvider": str(config.get("authProvider") or config.get("type") or "").strip().lower(),
        "kind": "provider",
    }


def validate_realtime_route(model_id: str, protocols: list[str]) -> None:
    if REALTIME_PROTOCOL in protocols and (model_id != VOICE_MODEL or len(protocols) != 1):
        raise ValueError(f"Gateway {REALTIME_PROTOCOL} requires a separate route for {VOICE_MODEL}.")
