import threading
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from nodes.agent_stream_runtime import AgentStreamRuntime
from src.providers import network_recovery
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlNetworkError, CurlTransportError, curl_exit_error
from src.runtime_cancellation import CancellationRequested
from tests.agent_invocation_helpers import configured_fake


@pytest.mark.parametrize("stream", [False, True])
def test_node_waits_for_its_endpoint_then_resumes_same_request(monkeypatch, stream):
    requests, events, waits, sends = [], [], [], []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_HEAD(self):
            requests.append((self.command, self.path, self.headers.get("Authorization")))
            self.send_response(405)  # The origin is reachable even if HEAD isn't an API operation.
            self.end_headers()

        def do_POST(self):
            requests.append((self.command, self.path, self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'data: {"answer":1}\n\n' if stream else b"done")

    # Reserve the port but don't listen until after two unsuccessful probes.
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler, bind_and_activate=False)
    server.server_bind()
    server_thread = threading.Thread(target=server.serve_forever)
    url = f"http://127.0.0.1:{server.server_port}/model?private=query"
    def sleep(seconds, cancel):
        assert not cancel()
        waits.append(seconds)
        if len(waits) == 4:
            server.server_activate()
            server_thread.start()

    class Agent:
        config = {"requestMaxRetries": 1}

        def Send(self, **kwargs):
            sends.append(1)
            transport = CurlHttpTransport()
            headers = {"Authorization": "Bearer test-only"}
            if stream:
                return list(transport.stream_sse_data(url=url, headers=headers, payload_json="original", timeout_sec=5))[0]
            return transport.request(url=url, method="POST", headers=headers, body=b"original").body

    monkeypatch.setattr(network_recovery, "sleep_with_cancel", sleep)
    try:
        value = AgentStreamRuntime(events.append).send(configured_fake(Agent()))
        assert value == ('{"answer":1}' if stream else "done")
        assert waits[:2] == [1, 10]
        assert len(waits) == 4 and all(0 < seconds <= 10 for seconds in waits[2:])
        assert sends == [1]
        assert requests == [("HEAD", "/", None), ("POST", "/model?private=query", b"original")]
        assert [e["stage"] for e in events] == ["network_retry", "network_reconnecting", "network_reconnected"]
        retry = events[0]["retry"]
        assert retry["attempt"] == retry["max_retries"] == 1
        assert retry["error"] and retry["retry_at_ms"] > 0
        assert "private" not in str(events)
    finally:
        if server_thread.is_alive():
            server.shutdown()
            server_thread.join()
        server.server_close()


def test_cancel_during_network_wait_stops_before_probe(monkeypatch):
    stop = threading.Event()
    def fail(*args, **kwargs):
        raise CurlNetworkError("offline", unsent=True)

    def sleep(seconds, cancelled):
        assert seconds == 10
        stop.set()
        assert cancelled()
        raise CancellationRequested()

    monkeypatch.setattr(network_recovery, "sleep_with_cancel", sleep)
    monkeypatch.setattr(CurlHttpTransport, "request", lambda *a, **k: pytest.fail("probe after stop"))
    request = network_recovery.reconnect_request(fail)
    with network_recovery.node_network_recovery(stop, retries=0), pytest.raises(CancellationRequested):
        request(CurlHttpTransport(), url="https://model.example/", method="POST")


def test_submitted_post_and_tls_error_do_not_enter_recovery(monkeypatch):
    monkeypatch.setattr(network_recovery, "sleep_with_cancel", lambda *args: pytest.fail("unexpected replay"))
    for code, size, connected in [(56, 125, 0.01), (28, 0, 0.01), (60, 0, 0)]:
        @network_recovery.reconnect_request
        def request(transport, **kwargs):
            raise curl_exit_error(code, "original failure", request_bytes=size, redirects=0,
                                  connect_seconds=connected)
        with network_recovery.node_network_recovery(None), pytest.raises(CurlTransportError, match="original failure"):
            request(CurlHttpTransport(), url="https://model.example/", method="POST")


def test_stream_failure_after_first_event_keeps_existing_provider_recovery(monkeypatch):
    monkeypatch.setattr(network_recovery, "sleep_with_cancel", lambda *args: pytest.fail("replayed visible output"))
    @network_recovery.reconnect_stream_open
    def source(transport, **kwargs):
        yield "first"
        raise CurlNetworkError("interrupted", unsent=False)
    with network_recovery.node_network_recovery(None):
        events = source(CurlHttpTransport(), url="https://model.example/")
        assert next(events) == "first"
        with pytest.raises(CurlNetworkError, match="interrupted"):
            next(events)


def test_harness_client_disconnect_cancels_pending_reconnect(monkeypatch):
    from src.cli_provider_runtime.http_transport import upstream_cancellation_scope
    client, gateway = socket.socketpair()
    with client, gateway, upstream_cancellation_scope(threading.Event(), client_socket=gateway):
        def offline(transport, **options):
            raise CurlNetworkError("offline", unsent=True)

        def disconnect(seconds, cancelled):
            if seconds == network_recovery.PROBE_INTERVAL:
                client.close()
                assert cancelled()
                raise CancellationRequested()

        monkeypatch.setattr(network_recovery, "sleep_with_cancel", disconnect)
        with pytest.raises(CancellationRequested):
            network_recovery.reconnect_request(offline)(CurlHttpTransport(), url="https://example.org")


def test_public_gateway_releases_waiting_request_on_client_disconnect(tmp_path, monkeypatch):
    import asyncio
    from fastapi import FastAPI
    from src.public_gateway.routes import register_public_gateway_routes
    from src.public_gateway.service import GatewayAuthorization
    from src.runtime_cancellation import sleep_with_cancel

    async def exercise():
        disconnected = asyncio.Event()
        loop = asyncio.get_running_loop()
        stopped = threading.Event()
        class Service:
            workspace_root = str(tmp_path)

            def authorize(self, *args):
                return GatewayAuthorization(True, "test", "test", None)

            def dispatch(self, *args, **kwargs):
                @network_recovery.reconnect_request
                def offline(transport, **options):
                    raise CurlNetworkError("offline", unsent=True)

                try:
                    offline(CurlHttpTransport(), url="http://127.0.0.1/model", method="POST")
                except CancellationRequested:
                    stopped.set()
                    raise

        def wait(seconds, cancel):
            if seconds == network_recovery.PROBE_INTERVAL:
                loop.call_soon_threadsafe(disconnected.set)
                sleep_with_cancel(2, cancel)
                pytest.fail("Gateway worker remained active after client disconnect")

        monkeypatch.setattr(network_recovery, "sleep_with_cancel", wait)
        app = FastAPI()
        register_public_gateway_routes(app, Service())
        body_read = False
        async def receive():
            nonlocal body_read
            if not body_read:
                body_read = True
                return {"type": "http.request", "body": b'{"model":"test"}'}
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            pass

        await asyncio.wait_for(app({
            "type": "http", "method": "POST", "path": "/v1/responses", "scheme": "http",
            "query_string": b"", "headers": [(b"content-type", b"application/json")],
            "client": ("127.0.0.1", 12345), "server": ("localhost", 80), "http_version": "1.1",
        }, receive, send), timeout=4)
        assert stopped.is_set()

    asyncio.run(exercise())


def test_curl_35_tls_handshake_is_unsent_network_error():
    err = curl_exit_error(35, "SSL connect error", request_bytes=0, redirects=0, connect_seconds=0.05)
    assert isinstance(err, CurlNetworkError)
    assert err.unsent is True
    assert err.curl_exit_code == 35
    sent = curl_exit_error(35, "SSL connect error", request_bytes=12, redirects=0, connect_seconds=0.05)
    assert isinstance(sent, CurlNetworkError)
    assert sent.unsent is False
    cert = curl_exit_error(60, "Peer cert failed", request_bytes=0, redirects=0, connect_seconds=0.05)
    assert type(cert) is CurlTransportError
