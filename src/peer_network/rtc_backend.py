"""Pluggable WebRTC DataChannel transport backend for peer_network.

Desktop/Linux/Termux use aiortc by default. Embedded Android registers a native
libwebrtc backend without pulling FFmpeg/PyAV/pylibsrtp into the APK.
"""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import threading
from typing import Awaitable, Protocol, runtime_checkable


class RtcInvalidStateError(RuntimeError):
    """Raised when an operation targets a closed or incompatible RTC state."""


@dataclass(frozen=True)
class RtcSessionDescription:
    sdp: str
    type: str


@runtime_checkable
class RtcBackend(Protocol):
    supports_candidate_pool: bool

    def ensure_available(self) -> None: ...

    def make_configuration(self, ice_servers: list[dict]) -> object: ...

    def make_session_description(self, sdp: str, kind: str) -> object: ...

    def create_peer_connection(self, configuration: object) -> object: ...

    def add_ice_candidate(
        self,
        pc: object,
        candidate: str | None,
        sdp_mid: str | None,
        sdp_mline_index: int | None,
    ) -> Awaitable[None]: ...

    def parse_lan_remote_description(self, sdp: str, kind: str, source: str) -> object: ...

    def invalid_state_errors(self) -> tuple[type[BaseException], ...]: ...

    def host_addresses(self) -> tuple[str, ...]: ...


def filter_lan_datachannel_sdp(sdp: str, source: str) -> str:
    """Validate and restrict a LAN DataChannel SDP to the signaling peer's UDP host candidate."""
    if not isinstance(sdp, str) or not sdp.strip():
        raise ValueError("局域网设备发送了无效的协商数据。")
    lines = sdp.replace("\r\n", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()

    media_indices = [idx for idx, line in enumerate(lines) if line.startswith("m=")]
    if len(media_indices) != 1:
        raise ValueError("局域网连接只允许一个数据通道传输。")

    media_start = media_indices[0]
    media_header = lines[media_start][2:].split()
    if len(media_header) != 4 or (media_header[0], media_header[2], media_header[3]) != (
        "application", "UDP/DTLS/SCTP", "webrtc-datachannel"
    ):
        raise ValueError("局域网连接只允许 WebRTC 数据通道。")

    try:
        expected_ip = ipaddress.ip_address(source)
    except ValueError as exc:
        raise ValueError("对方没有提供与信令 IP 对应的局域网直连地址。") from exc

    kept_lines = list(lines[:media_start + 1])
    matched_candidates = 0
    end_of_candidates = False

    for line in lines[media_start + 1:]:
        if line == "a=end-of-candidates":
            end_of_candidates = True
            kept_lines.append(line)
            continue
        if not line.startswith("a=candidate:"):
            kept_lines.append(line)
            continue
        parts = line[len("a=candidate:"):].split()
        # RFC 5245: foundation component transport priority connection-address port "typ" cand-type ...
        if len(parts) < 8 or parts[6] != "typ":
            raise ValueError("局域网设备发送了无效的协商数据。")
        try:
            component = int(parts[1])
            protocol = parts[2].lower()
            cand_ip = ipaddress.ip_address(parts[4])
            port = int(parts[5])
            cand_type = parts[7].lower()
        except ValueError as exc:
            raise ValueError("局域网设备发送了无效的协商数据。") from exc
        if (
            cand_type == "host"
            and protocol == "udp"
            and component == 1
            and cand_ip == expected_ip
            and 1 <= port <= 65535
        ):
            matched_candidates += 1
            kept_lines.append(line)

    if matched_candidates != 1 or not end_of_candidates:
        raise ValueError("对方没有提供与信令 IP 对应的局域网直连地址。")
    return "\r\n".join(kept_lines) + "\r\n"


class AiortcBackend:
    supports_candidate_pool = True

    def ensure_available(self) -> None:
        import aiortc  # noqa: F401 - fail explicitly when the installation is incomplete

    def make_configuration(self, ice_servers: list[dict]) -> object:
        from aiortc import RTCConfiguration, RTCIceServer

        return RTCConfiguration(iceServers=[RTCIceServer(**server) for server in ice_servers])

    def make_session_description(self, sdp: str, kind: str) -> object:
        from aiortc import RTCSessionDescription

        return RTCSessionDescription(sdp=sdp, type=kind)

    def create_peer_connection(self, configuration: object) -> object:
        from aiortc import RTCPeerConnection

        return RTCPeerConnection(configuration)

    async def add_ice_candidate(
        self,
        pc: object,
        candidate: str | None,
        sdp_mid: str | None,
        sdp_mline_index: int | None,
    ) -> None:
        from aiortc.sdp import candidate_from_sdp

        if candidate is None:
            await pc.addIceCandidate(None)
            return
        try:
            parsed = candidate_from_sdp(candidate.removeprefix("candidate:"))
        except (ValueError, IndexError, AssertionError) as exc:
            raise ValueError("Malformed browser ICE candidate.") from exc
        parsed.sdpMid = sdp_mid
        parsed.sdpMLineIndex = sdp_mline_index
        await pc.addIceCandidate(parsed)

    def parse_lan_remote_description(self, sdp: str, kind: str, source: str) -> object:
        from aiortc import RTCSessionDescription
        from aiortc.sdp import SessionDescription

        try:
            description = SessionDescription.parse(sdp)
        except (ValueError, AssertionError, KeyError, IndexError) as exc:
            raise ValueError("局域网设备发送了无效的协商数据。") from exc
        if len(description.media) != 1:
            raise ValueError("局域网连接只允许一个数据通道传输。")
        media = description.media[0]
        if (media.kind, media.profile, media.fmt) != ("application", "UDP/DTLS/SCTP", ["webrtc-datachannel"]):
            raise ValueError("局域网连接只允许 WebRTC 数据通道。")
        # ICE may reach the same host as signaling, never addresses supplied by an untrusted peer.
        media.ice_candidates = [
            candidate
            for candidate in media.ice_candidates
            if candidate.type == "host"
            and candidate.protocol == "udp"
            and candidate.component == 1
            and candidate.ip == source
            and 1 <= candidate.port <= 65535
        ]
        if len(media.ice_candidates) != 1 or not media.ice_candidates_complete:
            raise ValueError("对方没有提供与信令 IP 对应的局域网直连地址。")
        return RTCSessionDescription(sdp=str(description), type=kind)

    def invalid_state_errors(self) -> tuple[type[BaseException], ...]:
        try:
            from aiortc.exceptions import InvalidStateError

            return (RtcInvalidStateError, InvalidStateError)
        except ImportError:
            return (RtcInvalidStateError,)

    def host_addresses(self) -> tuple[str, ...]:
        from aioice.ice import get_host_addresses

        return tuple(sorted(get_host_addresses(use_ipv4=True, use_ipv6=True)))


_BACKEND_LOCK = threading.RLock()
_DEFAULT_BACKEND = AiortcBackend()
_ACTIVE_BACKEND: RtcBackend = _DEFAULT_BACKEND


def register_rtc_backend(backend: RtcBackend | None) -> None:
    if backend is not None and not isinstance(backend, RtcBackend):
        raise TypeError("RTC backend must implement RtcBackend")
    global _ACTIVE_BACKEND
    with _BACKEND_LOCK:
        _ACTIVE_BACKEND = backend if backend is not None else _DEFAULT_BACKEND


def get_rtc_backend() -> RtcBackend:
    with _BACKEND_LOCK:
        return _ACTIVE_BACKEND
