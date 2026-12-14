"""Tests for Android standalone runtime, HTTP bridge adapter, and native WebRTC backend."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading
import pytest

from src.android_http_adapter import AndroidHttpAdapter
from src.android_rtc_adapter import AndroidRtcBackend
from src.android_runtime import AndroidEmbeddedRuntime, prepare_android_workspace
from src.node_storage import runtime_paths
from src.peer_network.candidate_pool import CandidatePool
from src.peer_network.channel import PeerChannel
from src.peer_network.contracts import PeerCall, default_device_name
from src.peer_network.rtc_backend import (
    filter_lan_datachannel_sdp,
    get_rtc_backend,
    register_rtc_backend,
)
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlResponse, CurlTransportError, CurlTransportTimeout
from src.runtime_cancellation import CancellationRequested
from src.runtime_environment import is_android_runtime
from src.workspace_settings import get_workspace_root


class _FakeStreamHandle:
    def __init__(self, status: int, lines: list[str | None], error_kind: str = "", error_msg: str = ""):
        self._status = status
        self._lines = list(lines)
        self._error_kind = error_kind
        self._error_msg = error_msg
        self.closed = False

    def statusCode(self) -> int:
        return self._status

    def errorKind(self) -> str:
        return self._error_kind

    def errorMessage(self) -> str:
        return self._error_msg

    def readLine(self, timeout_ms: int):
        if self.closed or not self._lines:
            return None
        return self._lines.pop(0)

    def close(self) -> None:
        self.closed = True


class _FakeJavaHttpBridge:
    def __init__(self):
        self.requests: list[tuple[dict, bytes | None]] = []
        self.cancelled: list[str] = []
        self.next_result: dict = {
            "statusCode": 200,
            "headersJson": json.dumps({"Content-Type": "application/json"}),
            "bodyBytes": b'{"ok":true}',
            "errorKind": "",
            "errorMessage": "",
            "outputFileWritten": False,
        }
        self.next_stream: _FakeStreamHandle | None = None

    def cancelRequest(self, request_id: str) -> None:
        self.cancelled.append(request_id)

    def executeRequest(self, spec_json: str, body: bytes | None):
        spec = json.loads(spec_json)
        self.requests.append((spec, body))
        if spec.get("output_file") and self.next_result.get("outputFileWritten"):
            Path(spec["output_file"]).write_bytes(b"saved-payload")
        return dict(self.next_result)

    def openPostStream(self, spec_json: str, payload: bytes):
        spec = json.loads(spec_json)
        self.requests.append((spec, payload))
        assert self.next_stream is not None
        return self.next_stream


class _FakeChannelHandle:
    def __init__(self, label: str, ordered: bool):
        self._label = label
        self._ordered = ordered
        self._state = "open"
        self._listener = None
        self.peer_channel: _FakeChannelHandle | None = None
        self.closed = False

    def setListener(self, listener) -> None:
        self._listener = listener

    def label(self) -> str:
        return self._label

    def ordered(self) -> bool:
        return self._ordered

    def readyState(self) -> str:
        return self._state

    def bufferedAmount(self) -> int:
        return 0

    def sendBinary(self, payload: bytes) -> bool:
        if self._state != "open" or self.peer_channel is None:
            return False
        target = self.peer_channel
        if target._listener is not None:
            target._listener.onBinaryMessage(bytes(payload))
        return True

    def close(self) -> None:
        self._state = "closed"
        self.closed = True
        if self._listener is not None:
            self._listener.onStateChange("closed")


class _FakePeerHandle:
    def __init__(self, ice_servers: list[dict]):
        self.ice_servers = ice_servers
        self._listener = None
        self._local_sdp = ""
        self._local_type = ""
        self._signaling_state = "stable"
        self.remote_peer: _FakePeerHandle | None = None
        self.added_candidates: list[tuple[str, str, int]] = []
        self.closed = False

    def setListener(self, listener) -> None:
        self._listener = listener

    def createDataChannel(self, label: str, ordered: bool, negotiated: bool, channel_id: int):
        local = _FakeChannelHandle(label, ordered)
        if self.remote_peer is not None:
            remote = _FakeChannelHandle(label, ordered)
            local.peer_channel = remote
            remote.peer_channel = local
            if self.remote_peer._listener is not None:
                self.remote_peer._listener.onDataChannel(remote)
        return local

    def createOfferBlocking(self, timeout_ms: int) -> str:
        return "v=0\r\nm=application 9 UDP/DTLS/SCTP webrtc-datachannel\r\n"

    def createAnswerBlocking(self, timeout_ms: int) -> str:
        return "v=0\r\nm=application 9 UDP/DTLS/SCTP webrtc-datachannel\r\n"

    def setLocalDescriptionAndGatherBlocking(self, kind: str, sdp: str, gather_timeout_ms: int) -> str:
        self._local_type = kind
        self._local_sdp = sdp + "a=end-of-candidates\r\n"
        self._signaling_state = "have-local-offer" if kind == "offer" else "stable"
        return self._local_sdp

    def setRemoteDescriptionBlocking(self, kind: str, sdp: str, timeout_ms: int) -> None:
        self._signaling_state = "have-remote-offer" if kind == "offer" else "stable"

    def addIceCandidate(self, candidate: str, sdp_mid: str, sdp_mline_index: int) -> None:
        self.added_candidates.append((candidate, sdp_mid, sdp_mline_index))

    def localDescriptionSdp(self) -> str:
        return self._local_sdp

    def localDescriptionType(self) -> str:
        return self._local_type

    def signalingState(self) -> str:
        return self._signaling_state

    def close(self) -> None:
        self.closed = True


class _FakeJavaRtcBridge:
    def __init__(self):
        self.created: list[_FakePeerHandle] = []

    def isAvailable(self) -> bool:
        return True

    def localAddressesJson(self) -> str:
        return json.dumps(["192.168.1.25"])

    def createPeerConnection(self, ice_servers_json: str) -> _FakePeerHandle:
        handle = _FakePeerHandle(json.loads(ice_servers_json))
        self.created.append(handle)
        return handle


def test_android_env_overrides(monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    res = tmp_path / "res"
    monkeypatch.setenv("AGENTPARK_ANDROID_APP", "1")
    monkeypatch.setenv("AGENTPARK_WORKSPACE_ROOT", str(ws))
    monkeypatch.setenv("AGENTPARK_RESOURCE_ROOT", str(res))
    monkeypatch.setenv("AGENTPARK_DEVICE_NAME", "Pixel 9 Pro")

    assert is_android_runtime() is True
    assert get_workspace_root() == str(ws.resolve())
    assert runtime_paths._get_resource_root() == str(res.resolve())
    assert default_device_name() == "Pixel 9 Pro"


def test_curl_transport_routes_through_android_http_adapter(tmp_path):
    bridge = _FakeJavaHttpBridge()
    adapter = AndroidHttpAdapter(bridge)
    CurlHttpTransport.register_platform_backend(adapter)
    try:
        transport = CurlHttpTransport()
        resp = transport.request(
            url="https://api.example.com/v1/test",
            method="POST",
            headers={"Authorization": "Bearer secret"},
            body=b'{"hello":"world"}',
            timeout_sec=12,
        )
        assert resp.status_code == 200
        assert resp.body == '{"ok":true}'
        assert resp.headers["content-type"] == "application/json"
        assert bridge.requests[-1][0]["url"] == "https://api.example.com/v1/test"
        assert bridge.requests[-1][1] == b'{"hello":"world"}'

        # Streaming SSE
        bridge.next_stream = _FakeStreamHandle(
            200,
            ["event: delta", 'data: {"text":"hi"}', "", "data: [DONE]", None],
        )
        events = list(
            transport.stream_sse_data(
                url="https://api.example.com/v1/stream",
                headers={"Content-Type": "application/json"},
                payload_json='{"stream":true}',
                timeout_sec=10,
            )
        )
        assert events[:-1] == ['{"text":"hi"}', "[DONE]"]
        assert isinstance(events[-1], CurlResponse)
        assert events[-1].status_code == 200

        # Error mapping
        bridge.next_result = {
            "statusCode": 0,
            "headersJson": "{}",
            "bodyBytes": b"",
            "errorKind": "timeout",
            "errorMessage": "connect timed out",
            "outputFileWritten": False,
        }
        with pytest.raises(CurlTransportTimeout):
            transport.request(url="https://api.example.com/slow", timeout_sec=1)

        bridge.next_result["errorKind"] = "transport"
        with pytest.raises(CurlTransportError):
            transport.request(url="https://api.example.com/down", timeout_sec=1)

        cancel = threading.Event()
        cancel.set()
        with pytest.raises(CancellationRequested):
            transport.request(url="https://api.example.com/cancel", cancel_event=cancel)
    finally:
        CurlHttpTransport.register_platform_backend(None)


def test_filter_lan_datachannel_sdp_contract():
    valid_sdp = (
        "v=0\r\n"
        "o=- 1 2 IN IP4 127.0.0.1\r\n"
        "s=-\r\n"
        "t=0 0\r\n"
        "m=application 9 UDP/DTLS/SCTP webrtc-datachannel\r\n"
        "c=IN IP4 192.168.1.42\r\n"
        "a=candidate:1 1 udp 2122260223 192.168.1.42 54321 typ host\r\n"
        "a=candidate:2 1 udp 1686052607 203.0.113.10 54321 typ srflx raddr 192.168.1.42 rport 54321\r\n"
        "a=end-of-candidates\r\n"
    )
    filtered = filter_lan_datachannel_sdp(valid_sdp, "192.168.1.42")
    assert "192.168.1.42 54321 typ host" in filtered
    assert "203.0.113.10" not in filtered

    with pytest.raises(ValueError):
        filter_lan_datachannel_sdp(valid_sdp, "192.168.1.99")

    without_end = valid_sdp.replace("a=end-of-candidates\r\n", "")
    with pytest.raises(ValueError):
        filter_lan_datachannel_sdp(without_end, "192.168.1.42")


def test_android_rtc_backend_rpc_and_candidate_pool():
    async def _run():
        bridge = _FakeJavaRtcBridge()
        backend = AndroidRtcBackend(bridge)
        previous = get_rtc_backend()
        register_rtc_backend(backend)
        try:
            backend.ensure_available()
            assert backend.host_addresses() == ("192.168.1.25",)

            pool = CandidatePool(lambda: backend.make_configuration([]), lambda pc: pc.close())
            assert pool.claim(backend.make_configuration([])) is None

            from src.peer_network.ice import TurnIssuer
            relay_urls = ("turn:relay.example:3478?transport=tcp", "turn:relay.example:3478?transport=udp")
            relay = TurnIssuer(relay_urls, "test" * 8).issue("a" * 64).ice_servers[0]
            stun = "stun:203.0.113.10:3478"
            cfg = backend.make_configuration([{"urls": stun}, relay.model_dump()])
            pc_a = backend.create_peer_connection(cfg)
            pc_b = backend.create_peer_connection(cfg)
            assert bridge.created[0].ice_servers == [
                {"urls": stun, "username": "", "credential": ""},
                *[{"urls": url, "username": relay.username, "credential": relay.credential} for url in relay_urls],
            ]
            bridge.created[0].remote_peer = bridge.created[1]
            bridge.created[1].remote_peer = bridge.created[0]

            received_channels = []
            pc_b.on("datachannel", lambda ch: received_channels.append(ch))

            offer = await pc_a.createOffer()
            await pc_a.setLocalDescription(offer)
            assert pc_a.localDescription is not None
            assert "a=end-of-candidates" in pc_a.localDescription.sdp

            await pc_b.setRemoteDescription(backend.make_session_description(pc_a.localDescription.sdp, "offer"))
            answer = await pc_b.createAnswer()
            await pc_b.setLocalDescription(answer)
            await pc_a.setRemoteDescription(backend.make_session_description(pc_b.localDescription.sdp, "answer"))
            await backend.add_ice_candidate(pc_b, "candidate:1 1 udp 2122260223 192.168.1.25 40000 typ host", "0", 0)
            assert len(bridge.created[1].added_candidates) == 1

            ch_a = pc_a.createDataChannel("agentpark.v1", ordered=True)
            await asyncio.sleep(0.02)
            assert len(received_channels) == 1
            ch_b = received_channels[0]

            async def handle_call(call: PeerCall) -> dict:
                return {"echo": call.operation, "graph_id": call.graph_id}

            rpc_a = PeerChannel(ch_a, handle_call)
            rpc_b = PeerChannel(ch_b, handle_call)
            result = await rpc_a.call(PeerCall(operation="graphs", graph_id="mobile"))
            assert result == {"echo": "graphs", "graph_id": "mobile"}

            rpc_a.close()
            rpc_b.close()
            await pc_a.close()
            await pc_b.close()
        finally:
            register_rtc_backend(previous)

    asyncio.run(_run())


def test_prepare_android_workspace_seeds_defaults_without_overwriting(tmp_path):
    workspace = tmp_path / "workspace"
    resources = tmp_path / "resources"
    skill = Path(".agents/skills/knowledge/SKILL.md")
    (resources / skill).parent.mkdir(parents=True)
    (resources / skill).write_text("bundled skill", encoding="utf-8")
    (resources / "deploy" / "peer-network" / "client-trust").mkdir(parents=True)
    (resources / "SOUL.md").write_text("soul-default", encoding="utf-8")
    (resources / "deploy" / "peer-network" / "client-trust" / "AgentPark-Root-CA.crt").write_text("CERT", encoding="utf-8")

    prepare_android_workspace(workspace, resources)
    assert (workspace / "SOUL.md").read_text(encoding="utf-8") == "soul-default"
    assert (workspace / "deploy" / "peer-network" / "client-trust" / "AgentPark-Root-CA.crt").read_text(encoding="utf-8") == "CERT"
    cfg = json.loads((workspace / "config" / "config.json").read_text(encoding="utf-8"))
    assert cfg["server"]["host"] == "0.0.0.0"
    providers = workspace / "config" / "modelProvider.json"
    assert json.loads(providers.read_text(encoding="utf-8")) == {"providers": {}}
    existing = '{"providers":{"local":{"type":"openai"}}}'
    providers.write_text(existing, encoding="utf-8")

    # Existing user config must not be overwritten on upgrade.
    (workspace / "config" / "config.json").write_text('{"server":{"host":"127.0.0.1","port":9999}}', encoding="utf-8")
    prepare_android_workspace(workspace, resources)
    cfg2 = json.loads((workspace / "config" / "config.json").read_text(encoding="utf-8"))
    assert cfg2["server"]["port"] == 9999
    assert providers.read_text(encoding="utf-8") == existing
    assert (workspace / skill).read_text(encoding="utf-8") == "bundled skill"
    (workspace / skill).write_text("edited", encoding="utf-8")
    prepare_android_workspace(workspace, resources)
    assert (workspace / skill).read_text(encoding="utf-8") == "edited"


def test_embedded_runtime_starts_and_serves_local_api(monkeypatch, tmp_path):
    workspace = tmp_path / "android-ws"
    resources = Path(__file__).resolve().parents[1]
    # Disable cloud coordinator dialing during unit test so it never touches network.
    peer_dir = workspace / ".auth" / "peer-network"
    peer_dir.mkdir(parents=True)
    (peer_dir / "settings.json").write_text(
        json.dumps({"enabled": False, "server_ip": "", "signaling_url": "", "display_name": "TestPhone", "portal_board": True, "stun_urls": []}),
        encoding="utf-8",
    )

    monkeypatch.setenv("AGENTPARK_WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("AGENTPARK_RESOURCE_ROOT", str(resources))

    runtime = AndroidEmbeddedRuntime()
    rtc_bridge = _FakeJavaRtcBridge()
    previous_rtc = get_rtc_backend()
    try:
        info = runtime.start(
            workspace_root=str(workspace),
            resource_root=str(resources),
            device_name="TestPhone",
            preferred_port=18766,
            rtc_bridge=rtc_bridge,
        )
        assert info["running"] is True
        assert info["port"] >= 18766
        assert info["base_url"] == f"http://127.0.0.1:{info['port']}/"
        assert len(info["peer_id"]) == 64

        resp = CurlHttpTransport().request(url=f"http://127.0.0.1:{info['port']}/api/access/status", timeout_sec=10)
        assert resp.status_code == 200
        payload = json.loads(resp.body)
        assert payload["is_developer"] is True
        template = CurlHttpTransport().request(url=info["base_url"] + "api/nodes/templates/agent_node", timeout_sec=10)
        assert template.status_code == 200, template.body
    finally:
        runtime.stop()
        register_rtc_backend(previous_rtc)
        monkeypatch.delenv("AGENTPARK_ANDROID_APP", raising=False)
