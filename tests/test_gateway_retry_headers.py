import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from src.public_gateway.routes import register_public_gateway_routes
from src.provider_auth.credentials import ProviderRequestCredentials
from src.public_gateway.service import GatewayAuthorization, PublicGatewayService
from src.runtime_cancellation import CancellationRequested


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("auth_mode", ["api_key", "codex"])
def test_503_preserves_only_retry_headers_across_real_curl(tmp_path, monkeypatch, stream, auth_mode):
    requests = []

    class Unavailable(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers["Content-Type"], self.headers["Accept"], bool(payload.get("stream"))))
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Retry-After", "7")
            self.send_header("Retry-After-Ms", "7000")
            self.send_header("X-Should-Retry", "false")
            self.send_header("Set-Cookie", "test-only=private")
            self.end_headers()
            self.wfile.write(b'{"error":{"code":"service_unavailable"}}')

    with ThreadingHTTPServer(("127.0.0.1", 0), Unavailable) as upstream:
        worker = Thread(target=upstream.serve_forever, daemon=True)
        worker.start()
        try:
            config = {"type": "openai", "model": "test", "responsesApi": True, "supportmode": ["chat"],
                      "authMode": auth_mode, "apiKey": "fixture", "baseUrl": f"http://127.0.0.1:{upstream.server_port}/v1"}
            if auth_mode == "codex":
                monkeypatch.setattr("src.public_gateway.service.get_account", lambda *_: SimpleNamespace(id="fixture"))
                credentials = ProviderRequestCredentials(config["baseUrl"], {"Authorization": "Bearer fixture"})
                monkeypatch.setattr("src.cli_provider_runtime.gateway_dispatch.resolve_provider_request_credentials",
                                    lambda *_: credentials)
            monkeypatch.setattr("src.public_gateway.store.ConfigLoader.get_provider_config", lambda *_: dict(config))
            monkeypatch.setattr("src.public_gateway.store.ConfigLoader.get_provider_catalog", lambda *_: {"test": config})
            service = PublicGatewayService(str(tmp_path))
            service.replace_models({"models": [{"id": "test", "providerId": "test", "protocols": ["responses"]}]})
            key = service.create_key({"name": "loopback"})["created"]["key"]
            app = FastAPI()
            register_public_gateway_routes(app, service)
            with TestClient(app) as client:
                result = client.post("/v1/responses", json={"model": "test", "input": "test", "stream": stream},
                                     headers={"Authorization": f"Bearer {key}"})
        finally:
            upstream.shutdown()
            worker.join()

    assert len(requests) == 1
    path, content_type, accept, upstream_stream = requests[0]
    assert path == "/v1/responses" and content_type == "application/json"
    assert accept == "text/event-stream, application/json"
    assert upstream_stream == (auth_mode == "codex" or stream)
    assert result.status_code == 503 and result.json()["error"]["code"] == "service_unavailable"
    assert result.headers["retry-after"] == "7" and result.headers["retry-after-ms"] == "7000"
    assert result.headers["x-should-retry"] == "false"
    assert result.headers["x-request-id"] and "set-cookie" not in result.headers


def test_disconnect_before_response_is_logged_as_cancelled(tmp_path):
    service = PublicGatewayService(str(tmp_path))
    service.authorize = lambda *_: GatewayAuthorization(True)

    def dispatch(*args, **kwargs):
        from src.cli_provider_runtime.http_transport import _upstream_cancel_requested
        import time
        deadline = time.monotonic() + 2
        while not _upstream_cancel_requested():
            assert time.monotonic() < deadline, "disconnect did not cancel the pending request"
            time.sleep(0.01)
        raise CancellationRequested("Operation cancelled.")

    service.dispatch = dispatch
    app = FastAPI()
    register_public_gateway_routes(app, service)
    messages = iter([{"type": "http.request", "body": b'{"model":"test"}'}, {"type": "http.disconnect"}])

    async def receive():
        return next(messages)

    async def send(message):
        pass

    asyncio.run(app({"type": "http", "method": "POST", "path": "/v1/responses", "query_string": b"",
                     "headers": [(b"content-type", b"application/json")]}, receive, send))
    entries = [json.loads(line) for line in (tmp_path / ".runtime/public-gateway-access.log").read_text().splitlines()]
    assert [entry["event"] for entry in entries] == ["request_received", "request_cancelled", "client_disconnected"]
    assert entries[1]["status"] == entries[2]["status"] == 499
    assert entries[1]["requestId"] == entries[2]["requestId"]
