"""Failover changes the device exit, retaining the provider and request."""
import asyncio
import json
from threading import Thread
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.peer_network.egress_contract import HttpsEgressRoute
from src.peer_network.egress import EgressUnavailable
from src.peer_network.egress_journal import EgressJournal
from src.peer_network.egress_origin import EgressRetry, egress_origin_scope, take_curl_egress_args
from src.providers.curl_transport import CurlHttpTransport, CurlResponse, CurlTransportError
from src.providers.curl_types import CurlTransportTimeout, connection_failure_trigger
from src.providers.openai_curl_transport import OpenAICurlTransport
from src.providers.openai_egress_retry import retry_openai_egress
from src.providers.openai_transport import OpenAITransport
from src.providers.openai_transport_errors import OpenAIHttpError, OpenAITransportError
from src.public_gateway.routes import register_public_gateway_routes
from src.public_gateway.service import PublicGatewayService
from src.harness.responses_gateway import HarnessResponsesGateway
from nodes.claude_node.runtime.provider_gateway import ClaudeProviderGateway


URL = "https://model.example.test/v1/responses"


@pytest.fixture
def peers(tmp_path):
    loop = asyncio.new_event_loop()
    thread = Thread(target=loop.run_forever, daemon=True)
    thread.start()
    opened = []
    devices = [SimpleNamespace(peer_id=name, name=name) for name in ("backup-1", "backup-2")]

    async def open_peer(peer_id, host):
        opened.append(peer_id)
        return peer_id, HttpsEgressRoute(host, 51001 + [device.peer_id for device in devices].index(peer_id))

    service = SimpleNamespace(
        event_loop=loop, egress_journal=EgressJournal(tmp_path / "egress.sqlite"),
        egress=SimpleNamespace(candidates=lambda: devices, open=open_peer, close=lambda _: None),
    )
    try:
        yield service, opened
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()


def _client(tmp_path, monkeypatch, service):
    config = {
        "type": "openai", "model": "shared-model", "supportmode": ["chat"], "responsesApi": True,
        "authMode": "api_key", "baseUrl": URL.removesuffix("/responses"), "apiKey": "fixture-key",
    }
    monkeypatch.setattr("src.public_gateway.store.ConfigLoader.get_provider_catalog", lambda _: {"original": config})
    monkeypatch.setattr("src.public_gateway.store.ConfigLoader.get_provider_config", lambda *_: dict(config))
    gateway = PublicGatewayService(str(tmp_path), peer_service=lambda: service)
    gateway.replace_models({"models": [{"id": "shared-model", "providerId": "original", "protocols": ["responses"]}]})
    key = gateway.create_key({"name": "failover-test"})["created"]["key"]
    app = FastAPI()
    register_public_gateway_routes(app, gateway)
    client = TestClient(app)
    client.headers["Authorization"] = f"Bearer {key}"
    return client


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("peer_available", [False, True])
def test_gateway_uses_peer_before_waiting_for_direct_recovery(tmp_path, monkeypatch, peers, stream, peer_available):
    from src.providers import network_recovery
    from src.providers.curl_types import curl_exit_error

    service, opened = peers
    if not peer_available:
        monkeypatch.setattr(service.egress, "candidates", lambda: [])
    client = _client(tmp_path, monkeypatch, service)
    probes = []
    body = {"id": "resp_ok", "object": "response", "status": "completed", "model": "shared-model", "output": []}

    def exchange(url):
        if take_curl_egress_args(url) is None and not probes:
            raise curl_exit_error(7, "offline", request_bytes=0, redirects=0, connect_seconds=0)
        return CurlResponse(json.dumps(body), 200)

    @network_recovery.reconnect_request
    def request(transport, **options):
        if options.get("method") == "HEAD":
            probes.append(options["url"])
            return CurlResponse("", 200)
        return exchange(options["url"])

    @network_recovery.reconnect_stream_open
    def sse(transport, **options):
        response = exchange(options["url"])
        yield json.dumps({"type": "response.completed", "response": response.json()})
        yield response

    monkeypatch.setattr(CurlHttpTransport, "request", request)
    monkeypatch.setattr(CurlHttpTransport, "stream_sse_data", sse)
    monkeypatch.setattr(network_recovery, "sleep_with_cancel", lambda seconds, cancel: None)
    response = client.post("/v1/responses", json={"model": "shared-model", "input": "hello", "stream": stream})
    assert response.status_code == 200 and "resp_ok" in response.text
    assert opened == (["backup-1"] if peer_available else [])
    assert probes == ([] if peer_available else ["https://model.example.test/"])


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", [5, 6, 7, 28, 35, 97, 503, "upload", "first_byte", "stream_idle", "request"])
def test_gateway_tries_next_device_without_changing_request(tmp_path, monkeypatch, peers, stream, failure):
    service, opened = peers
    client = _client(tmp_path, monkeypatch, service)
    calls = []

    def send(transport, *, url, headers, payload_json, **_):
        route = take_curl_egress_args(url)
        calls.append((transport.provider_id, url, dict(headers), payload_json, route))
        if route is None:
            if failure == 503:
                return CurlResponse('{"error":"overloaded"}', 503)
            if isinstance(failure, str):
                raise CurlTransportTimeout("deadline expired", phase=failure)
            raise CurlTransportError("connection failed", curl_exit_code=failure)
        if route[-1].endswith(":51001"):
            if isinstance(failure, str):
                raise CurlTransportTimeout("backup deadline expired", phase=failure)
            raise CurlTransportError("TLS handshake failed", curl_exit_code=35)
        return CurlResponse(json.dumps({"id": "resp_ok", "object": "response", "status": "completed",
                                       "model": "shared-model", "output": []}), 200)

    def sse(transport, **kwargs):
        response = send(transport, **kwargs)
        if response.status_code == 200:
            yield json.dumps({"type": "response.completed", "response": response.json()})
        yield response

    monkeypatch.setattr(CurlHttpTransport, "post_json_response", send)
    monkeypatch.setattr(CurlHttpTransport, "stream_sse_data", sse)
    response = client.post("/v1/responses", json={"model": "shared-model", "input": "hello", "stream": stream})
    assert response.status_code == 200, response.text
    assert "resp_ok" in response.text
    assert opened == ["backup-1", "backup-2"]
    assert len(calls) == 3
    assert all(call[:4] == calls[0][:4] for call in calls)
    assert calls[0][2]["Authorization"] == "Bearer fixture-key"
    events = service.egress_journal.recent()
    trigger = f"timeout_{failure}" if isinstance(failure, str) else ("503" if failure == 503 else f"curl_{failure}")
    failed = trigger if stream and failure in {"upload", "first_byte", "stream_idle"} else "connection_failed"
    assert [(event["target_name"], event["outcome"]) for event in reversed(events)] == [
        ("backup-1", failed), ("backup-2", "completed"),
    ]
    assert events[-1]["trigger"] == trigger
    assert events[0]["trigger"] == (trigger if isinstance(failure, str) else "curl_35")
    assert all(event["at"] and event["finished_at"] for event in events)
    assert "fixture-key" not in json.dumps(events)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", [56, 60, 401, 403, 429, 503])
def test_gateway_does_not_route_ambiguous_or_account_errors(tmp_path, monkeypatch, peers, stream, failure):
    service, opened = peers
    client = _client(tmp_path, monkeypatch, service)
    calls = []

    def send(_transport, **kwargs):
        calls.append(kwargs)
        if failure < 100:
            raise CurlTransportError("timeout, read or certificate failure", curl_exit_code=failure)
        headers = {"Retry-After": "7"} if failure == 503 else {}
        return CurlResponse('{"error":"not eligible"}', failure, headers)

    def sse(transport, **kwargs):
        yield send(transport, **kwargs)

    monkeypatch.setattr(CurlHttpTransport, "post_json_response", send)
    monkeypatch.setattr(CurlHttpTransport, "stream_sse_data", sse)
    response = client.post("/v1/responses", json={"model": "shared-model", "input": "hello", "stream": stream})
    assert response.status_code == (502 if failure < 100 else failure)
    assert len(calls) == 1
    assert opened == []


@pytest.mark.parametrize("stream", [False, True])
def test_builtin_conversation_routes_tls_failure_even_without_local_retries(peers, stream):
    service, opened = peers
    host = SimpleNamespace(config={"timeoutMs": 1000, "maxRetries": 0, "streamMaxRetries": 0, "retryDelaySec": 0})
    transport = OpenAITransport(host)
    calls = []

    def send(**kwargs):
        calls.append(kwargs)
        if take_curl_egress_args(kwargs["url"]) is None:
            try:
                raise CurlTransportError("TLS handshake failed", curl_exit_code=35)
            except CurlTransportError as cause:
                raise OpenAITransportError(str(cause), retry_scope="request") from cause
        return {"ok": True}

    host._curl_post_json_once = send
    host._stream_responses_once = send
    with egress_origin_scope(service, "default/Agent21"):
        if stream:
            result = transport._stream_responses_with_retry(endpoint="responses", url=URL, headers={},
                payload_json="{}", stream_handler=lambda _: None)
        else:
            result = transport._post_json_with_retry(endpoint="responses", url=URL, headers={}, payload_json="{}")
    assert result == {"ok": True}
    assert len(calls) == 2
    assert opened == ["backup-1"]


def test_all_failed_devices_are_bounded_and_preserve_last_error(peers):
    service, opened = peers
    errors = []

    def send():
        take_curl_egress_args(URL)
        try:
            raise CurlTransportError("TLS handshake failed", curl_exit_code=35)
        except CurlTransportError as cause:
            error = OpenAITransportError(str(cause))
            errors.append(error)
            raise error from cause

    with egress_origin_scope(service, "default/Agent21"):
        with pytest.raises(OpenAITransportError) as caught:
            retry_openai_egress(EgressRetry(), URL, OpenAIHttpError(503, "overloaded"),
                                safe=True, execute=send, cancel_source=None)
    assert opened == ["backup-1", "backup-2"]
    assert caught.value is errors[-1]
    assert [event["outcome"] for event in service.egress_journal.recent()].count("connection_failed") == 2


@pytest.mark.parametrize("safe,output_started", [(False, False), (True, True)])
@pytest.mark.parametrize("failure", [503, 28, "first_byte", "stream_idle"])
def test_output_or_tools_prevent_replaying_a_request(peers, safe, output_started, failure):
    service, opened = peers
    error = OpenAIHttpError(503, "overloaded") if failure == 503 else OpenAITransportError("deadline expired")
    if failure != 503:
        error.__cause__ = (CurlTransportTimeout("deadline expired", phase=failure) if isinstance(failure, str)
                           else CurlTransportError("deadline expired", curl_exit_code=failure))
    error.output_started = output_started
    with egress_origin_scope(service, "default/Agent21"):
        assert retry_openai_egress(EgressRetry(), URL, error, safe=safe,
                                  execute=lambda: pytest.fail("request replayed"), cancel_source=None) is None
    assert opened == []


def test_openai_wrapper_retains_structured_curl_failure(monkeypatch):
    transport = OpenAICurlTransport()

    def fail(**_):
        raise CurlTransportError("TLS handshake failed", curl_exit_code=35)

    monkeypatch.setattr(transport, "_curl_post_once_raw", fail)
    with pytest.raises(OpenAITransportError) as caught:
        transport._curl_post_json_once(url=URL, headers={}, payload_json="{}", timeout_sec=1)
    assert connection_failure_trigger(caught.value) == "curl_35"
    assert connection_failure_trigger(CurlTransportError("curl: (35) unstructured message")) is None


def test_unreachable_peer_is_skipped_and_each_target_remains_in_history(peers):
    service, opened = peers
    original_open = service.egress.open

    async def open_peer(peer_id, host):
        if peer_id == "backup-1":
            opened.append(peer_id)
            raise EgressUnavailable("offline")
        return await original_open(peer_id, host)

    service.egress.open = open_peer
    with egress_origin_scope(service, "project/Agent21"):
        attempt = EgressRetry().start(URL, "curl_35", safe=True)
        assert attempt is not None
        attempt.finish("completed")
    assert opened == ["backup-1", "backup-2"]
    assert [(event["target_name"], event["outcome"]) for event in reversed(service.egress_journal.recent())] == [
        ("backup-1", "connection_failed"), ("backup-2", "completed"),
    ]


@pytest.mark.parametrize("protocol", ["responses", "chat", "messages"])
@pytest.mark.parametrize("stream", [False, True])
def test_native_gateway_preserves_node_routing_across_http_threads(monkeypatch, peers, protocol, stream):
    service, opened = peers
    config = {"type": "openai", "model": "model", "supportmode": ["chat"], "responsesApi": True,
              "authMode": "api_key", "apiKey": "fixture", "baseUrl": URL.removesuffix("/responses")}
    monkeypatch.setattr("src.config_loader.ConfigLoader.get_provider_config", lambda *_: dict(config))
    gateway = ClaudeProviderGateway() if protocol == "messages" else HarnessResponsesGateway()
    calls = []

    def send(_transport, *, url, **_):
        route = take_curl_egress_args(url)
        calls.append(route)
        if route is None:
            raise CurlTransportError("TLS handshake failed", curl_exit_code=35)
        return CurlResponse(json.dumps({"id": "resp_ok", "object": "response", "status": "completed", "model": "model",
            "output": [{"id": "msg_ok", "type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": "ready", "annotations": []}]}]}), 200)

    def sse(transport, **kwargs):
        response = send(transport, **kwargs)
        yield json.dumps({"type": "response.output_text.delta", "delta": "ready"})
        yield json.dumps({"type": "response.completed", "response": response.json()})
        yield response

    monkeypatch.setattr(CurlHttpTransport, "post_json_response", send)
    monkeypatch.setattr(CurlHttpTransport, "stream_sse_data", sse)
    suffix = {"responses": "/responses", "chat": "/chat/completions", "messages": "/v1/messages"}[protocol]
    try:
        with egress_origin_scope(service, "project/Agent21"):
            lease = gateway.register("original")
        body = json.dumps({"model": "model", "input": "hello", "stream": stream, "max_tokens": 64,
                           "messages": [{"role": "user", "content": "hello"}]}).encode()
        response = CurlHttpTransport().request(url=lease.base_url + suffix, method="POST", body=body,
                                               headers={"Content-Type": "application/json"}, timeout_sec=5)
        assert response.status_code == 200, response.body
        assert "ready" in response.body
        assert opened == ["backup-1"]
        assert len(calls) == 2
        assert service.egress_journal.recent()[0]["source"] == "project/Agent21"
        # Another lease registered outside the node context must not inherit it.
        independent = gateway.register("original")
        response = CurlHttpTransport().request(url=independent.base_url + suffix, method="POST", body=body,
                                               headers={"Content-Type": "application/json"}, timeout_sec=5)
        assert response.status_code == 502
        assert opened == ["backup-1"]
    finally:
        gateway.close()
