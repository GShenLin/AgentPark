"""Python RtcBackend adapter backed by Android's native libwebrtc Java bridge."""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from typing import Callable

from src.peer_network.rtc_backend import (
    RtcInvalidStateError,
    RtcSessionDescription,
    filter_lan_datachannel_sdp,
)

LOGGER = logging.getLogger(__name__)
ICE_GATHER_TIMEOUT_MS = 10000


def _coerce_bytes(raw) -> bytes:
    if isinstance(raw, bytes):
        return raw
    if isinstance(raw, bytearray):
        return bytes(raw)
    if isinstance(raw, memoryview):
        return raw.tobytes()
    return bytes(raw)


class _EventEmitter:
    def __init__(self) -> None:
        self._listeners: dict[str, list[Callable]] = {}

    def on(self, event: str, handler: Callable | None = None):
        if handler is not None:
            self._listeners.setdefault(event, []).append(handler)
            return handler

        def decorator(fn: Callable) -> Callable:
            self._listeners.setdefault(event, []).append(fn)
            return fn

        return decorator

    def _emit(self, event: str, *args) -> None:
        for handler in list(self._listeners.get(event, ())):
            try:
                handler(*args)
            except Exception:
                LOGGER.exception("Android RTC event handler failed for %s", event)


class AndroidRtcDataChannel(_EventEmitter):
    """Asyncio-friendly wrapper over AndroidRtcBridge.ChannelHandle."""

    def __init__(self, handle, loop: asyncio.AbstractEventLoop) -> None:
        super().__init__()
        self._handle = handle
        self._loop = loop
        self.label: str = str(handle.label())
        self.ordered: bool = bool(handle.ordered())
        self._ready_state: str = str(handle.readyState())
        self._handle.setListener(self)

    @property
    def readyState(self) -> str:
        try:
            self._ready_state = str(self._handle.readyState())
        except Exception:
            pass
        return self._ready_state

    @property
    def bufferedAmount(self) -> int:
        try:
            return int(self._handle.bufferedAmount())
        except Exception:
            return 0

    def send(self, data: bytes | str) -> None:
        if self.readyState != "open":
            raise RtcInvalidStateError("Data channel is not open.")
        payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        ok = bool(self._handle.sendBinary(payload))
        if not ok:
            raise RtcInvalidStateError("Data channel failed to queue payload.")

    def close(self) -> None:
        self._ready_state = "closed"
        try:
            self._handle.close()
        except Exception:
            pass

    # Callbacks invoked from Java WebRTC observer threads
    def onStateChange(self, state: str) -> None:
        normalized = str(state)
        self._ready_state = normalized
        if normalized == "open":
            self._dispatch_loop("open")
        elif normalized == "closed":
            self._dispatch_loop("close")

    def onBinaryMessage(self, payload) -> None:
        raw = _coerce_bytes(payload)
        self._dispatch_loop("message", raw)

    def _dispatch_loop(self, event: str, *args) -> None:
        if self._loop.is_closed():
            return
        try:
            self._loop.call_soon_threadsafe(self._emit, event, *args)
        except RuntimeError:
            pass


class AndroidRtcPeerConnection(_EventEmitter):
    """Asyncio-friendly wrapper over AndroidRtcBridge.PeerHandle."""

    def __init__(self, handle, loop: asyncio.AbstractEventLoop) -> None:
        super().__init__()
        self._handle = handle
        self._loop = loop
        self._lock = threading.Lock()
        self._connection_state: str = "new"
        self._ice_connection_state: str = "new"
        self._signaling_state: str = "stable"
        self._local_description: RtcSessionDescription | None = None
        self._closed = False
        self._handle.setListener(self)

    @property
    def connectionState(self) -> str:
        return self._connection_state

    @property
    def iceConnectionState(self) -> str:
        return self._ice_connection_state

    @property
    def signalingState(self) -> str:
        return self._signaling_state

    @property
    def localDescription(self) -> RtcSessionDescription | None:
        sdp = self._handle.localDescriptionSdp()
        kind = self._handle.localDescriptionType()
        if sdp and kind:
            self._local_description = RtcSessionDescription(sdp=str(sdp), type=str(kind))
        return self._local_description

    def createDataChannel(self, label: str, *, ordered: bool = True, negotiated: bool = False, id: int | None = None):
        if self._closed:
            raise RtcInvalidStateError("PeerConnection is closed.")
        channel_id = -1 if id is None else int(id)
        handle = self._handle.createDataChannel(str(label), bool(ordered), bool(negotiated), channel_id)
        return AndroidRtcDataChannel(handle, self._loop)

    async def createOffer(self) -> RtcSessionDescription:
        if self._closed:
            raise RtcInvalidStateError("PeerConnection is closed.")
        sdp = await asyncio.to_thread(self._handle.createOfferBlocking, 15000)
        return RtcSessionDescription(sdp=str(sdp), type="offer")

    async def createAnswer(self) -> RtcSessionDescription:
        if self._closed:
            raise RtcInvalidStateError("PeerConnection is closed.")
        sdp = await asyncio.to_thread(self._handle.createAnswerBlocking, 15000)
        return RtcSessionDescription(sdp=str(sdp), type="answer")

    async def setLocalDescription(self, description: RtcSessionDescription) -> None:
        if self._closed:
            raise RtcInvalidStateError("PeerConnection is closed.")
        gathered_sdp = await asyncio.to_thread(
            self._handle.setLocalDescriptionAndGatherBlocking,
            str(description.type),
            str(description.sdp),
            ICE_GATHER_TIMEOUT_MS,
        )
        self._local_description = RtcSessionDescription(sdp=str(gathered_sdp), type=str(description.type))
        self._signaling_state = str(self._handle.signalingState() or self._signaling_state)

    async def setRemoteDescription(self, description: RtcSessionDescription) -> None:
        if self._closed:
            raise RtcInvalidStateError("PeerConnection is closed.")
        await asyncio.to_thread(
            self._handle.setRemoteDescriptionBlocking,
            str(description.type),
            str(description.sdp),
            15000,
        )
        self._signaling_state = str(self._handle.signalingState() or self._signaling_state)

    async def addIceCandidate(self, candidate: dict | None) -> None:
        if self._closed:
            raise RtcInvalidStateError("PeerConnection is closed.")
        if candidate is None:
            return
        await asyncio.to_thread(
            self._handle.addIceCandidate,
            str(candidate["candidate"]),
            str(candidate.get("sdp_mid") or ""),
            int(candidate.get("sdp_mline_index") or 0),
        )

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._connection_state = "closed"
        await asyncio.to_thread(self._handle.close)
        self._dispatch_loop("connectionstatechange")

    # Callbacks invoked from Java WebRTC observer threads
    def onConnectionStateChange(self, conn_state: str, ice_state: str, signaling_state: str) -> None:
        self._connection_state = str(conn_state)
        self._ice_connection_state = str(ice_state)
        self._signaling_state = str(signaling_state)
        self._dispatch_loop("connectionstatechange")

    def onDataChannel(self, channel_handle) -> None:
        def _deliver() -> None:
            wrapped = AndroidRtcDataChannel(channel_handle, self._loop)
            self._emit("datachannel", wrapped)

        if not self._loop.is_closed():
            try:
                self._loop.call_soon_threadsafe(_deliver)
            except RuntimeError:
                pass

    def _dispatch_loop(self, event: str, *args) -> None:
        if self._loop.is_closed():
            return
        try:
            self._loop.call_soon_threadsafe(self._emit, event, *args)
        except RuntimeError:
            pass


class AndroidRtcBackend:
    """Implements RtcBackend using Android's native Google WebRTC via AndroidRtcBridge."""

    supports_candidate_pool = False

    def __init__(self, java_bridge) -> None:
        self._bridge = java_bridge

    def ensure_available(self) -> None:
        if not bool(self._bridge.isAvailable()):
            raise RuntimeError("Android native WebRTC engine is unavailable.")

    def make_configuration(self, ice_servers: list[dict]) -> object:
        endpoints = []
        for server in ice_servers:
            urls = server["urls"]
            if isinstance(urls, str):
                urls = [urls]
            if not isinstance(urls, list) or not urls or not all(isinstance(url, str) and url for url in urls):
                raise ValueError("ICE servers require a URL or a nonempty list of URLs.")
            for url in urls:
                endpoints.append((url, server.get("username", ""), server.get("credential", "")))
        return tuple(endpoints)

    def make_session_description(self, sdp: str, kind: str) -> RtcSessionDescription:
        return RtcSessionDescription(sdp=str(sdp), type=str(kind))

    def create_peer_connection(self, configuration: object) -> AndroidRtcPeerConnection:
        loop = asyncio.get_running_loop()
        servers = [
            {"urls": urls, "username": username, "credential": credential}
            for urls, username, credential in (configuration or ())
        ]
        handle = self._bridge.createPeerConnection(json.dumps(servers, ensure_ascii=False))
        return AndroidRtcPeerConnection(handle, loop)

    async def add_ice_candidate(
        self,
        pc: object,
        candidate: str | None,
        sdp_mid: str | None,
        sdp_mline_index: int | None,
    ) -> None:
        if candidate is None:
            await pc.addIceCandidate(None)
            return
        await pc.addIceCandidate({
            "candidate": candidate,
            "sdp_mid": sdp_mid,
            "sdp_mline_index": sdp_mline_index,
        })

    def parse_lan_remote_description(self, sdp: str, kind: str, source: str) -> RtcSessionDescription:
        filtered = filter_lan_datachannel_sdp(sdp, source)
        return RtcSessionDescription(sdp=filtered, type=str(kind))

    def invalid_state_errors(self) -> tuple[type[BaseException], ...]:
        return (RtcInvalidStateError,)

    def host_addresses(self) -> tuple[str, ...]:
        raw = str(self._bridge.localAddressesJson() or "[]")
        try:
            items = json.loads(raw)
        except json.JSONDecodeError:
            return ()
        return tuple(sorted(str(item) for item in items if item))
