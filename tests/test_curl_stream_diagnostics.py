import json
import socket
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from urllib.parse import urlsplit

import pytest

from src.providers.curl_transport import CurlHttpTransport, CurlResponse, CurlTransportError
from src.providers.curl_stream_diagnostics import CurlUploadProgress, METRICS_MARKER, read_stream_stderr
from src.peer_network.egress_contract import HttpsEgressRoute
from src.peer_network.egress_origin import RoutedAttempt


@contextmanager
def server(body, *, truncate=False, status=200, first_delay=0, inter_event_delay=0):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            time.sleep(first_delay)
            self.send_response(status)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body) + (100 if truncate else 0)))
            self.end_headers()
            try:
                if inter_event_delay:
                    first, separator, rest = body.partition(b"\n\n")
                    self.wfile.write(first + separator)
                    self.wfile.flush()
                    time.sleep(inter_event_delay)
                    self.wfile.write(rest)
                else:
                    self.wfile.write(body)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return  # A deadline test intentionally disconnects the client.
            if truncate:
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=httpd.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}/responses"
    finally:
        httpd.shutdown()
        httpd.server_close()
        worker.join(timeout=2)


def transport():
    instance = CurlHttpTransport()
    instance.events = []
    instance.tool_event_callback = instance.events.append
    return instance


def terminal(instance):
    events = [json.loads(e["message"]) for e in instance.events if e.get("stage") == "curl_stream_end"]
    assert len(events) == 1
    return events[0]


def test_real_curl_records_status_and_phase_timings_without_credentials():
    instance = transport()
    body = 'data: {"text":"中文"}\n\n'.encode("utf-8")
    with server(body) as url:
        items = list(instance.stream_sse_data(url=url, headers={"Authorization": "Bearer secret-test"},
                                             payload_json="{}", timeout_sec=5))
    assert items[0] == '{"text":"中文"}'
    assert isinstance(items[-1], CurlResponse)
    assert items[-1].status_code == 200
    end = terminal(instance)
    assert end["reason"] == "eof"
    assert end["return_code"] == 0
    assert end["eof"] is True
    assert end["received_bytes"] == len(body)
    assert 0 <= end["queue_wait_ms"] <= end["first_byte_ms"] <= end["elapsed_ms"]
    assert end["receive_ms"] >= 0
    assert end["tail_wait_ms"] >= 0
    assert end["curl_timings"]["http_code"] == 200
    assert end["curl_timings"]["first_byte_seconds"] >= end["curl_timings"]["connect_seconds"]
    assert "secret-test" not in json.dumps(instance.events)


def test_truncated_connection_retains_curl_error_and_does_not_yield_partial_json():
    instance = transport()
    body = b'data: {"type":"response.output_item.done"}\n\ndata: {"type":"response.completed","unfinished":"'
    with server(body, truncate=True) as url:
        stream = instance.stream_sse_data(url=url, headers={}, payload_json="{}", timeout_sec=5)
        assert next(stream) == '{"type":"response.output_item.done"}'
        with pytest.raises(CurlTransportError, match=r"curl: \(18\)"):
            list(stream)
    end = terminal(instance)
    assert end["reason"] == "transport_error"
    assert end["eof"] is True
    assert end["return_code"] == 18
    assert end["stderr"]
    assert end["curl_timings"]["http_code"] == 200


def test_clean_http_eof_with_partial_line_is_protocol_failure():
    instance = transport()
    with server(b'data: {"unfinished":"') as url:
        with pytest.raises(CurlTransportError, match="unterminated line"):
            list(instance.stream_sse_data(url=url, headers={}, payload_json="{}", timeout_sec=5))
    end = terminal(instance)
    assert end["reason"] == "truncated_line"
    assert end["return_code"] == 0


def test_consumer_close_records_transport_cleanup():
    instance = transport()
    with server(b'data: first\n\ndata: second\n\n') as url:
        stream = instance.stream_sse_data(url=url, headers={}, payload_json="{}", timeout_sec=5)
        assert next(stream) == "first"
        stream.close()
    end = terminal(instance)
    assert end["reason"] == "consumer_closed"
    assert end["return_code"] is not None


def test_stderr_separates_timing_record_from_network_error():
    stderr = BytesIO(("curl: (35) TLS failed\n" + METRICS_MARKER +
                      '{"http_code":"000","connect_seconds":0.1}\n').encode())
    message, timings = read_stream_stderr(stderr)
    assert message == "curl: (35) TLS failed"
    assert timings == {"http_code": 0, "connect_seconds": 0.1}


def test_routed_curl_meter_with_blank_times_is_parsed_and_removed_from_errors():
    meter = (
        b"  0      0   0      0   0      0      0      0                              0\r"
        b"100 249.8k   0      0 100 249.8k      0 192.2k   00:01   00:01         245.9k"
    )
    progress = CurlUploadProgress(BytesIO(meter))
    assert progress.poll()
    assert progress.uploaded == (100, b"249.8k")
    assert progress.complete

    error = "curl: (56) schannel: server closed abruptly (missing close_notify)"
    stderr = BytesIO(meter + b"\r" + error.encode() + b"\n")
    assert read_stream_stderr(stderr) == (error, {})


def test_http_error_body_without_newline_retains_status():
    instance = transport()
    body = b'{"error":"invalid request"}'
    with server(body, status=400) as url:
        items = list(instance.stream_sse_data(url=url, headers={}, payload_json="{}", timeout_sec=5))
    assert items[-1].status_code == 400
    assert items[-1].body == body.decode()
    assert terminal(instance)["reason"] == "http_error"


def test_first_byte_deadline_expires_before_the_longer_stream_idle_timeout():
    instance = transport()
    with server(b"data: late\n\n", first_delay=.75) as url:
        with pytest.raises(CurlTransportError, match="first-byte timeout after 0.25s") as error:
            list(instance.stream_sse_data(url=url, headers={}, payload_json="{}",
                                         timeout_sec=5, first_byte_timeout_sec=.25))
    end = terminal(instance)
    assert end["reason"] == "first_byte_timeout"
    assert end["first_byte_ms"] is None
    assert end["killed"]
    # A deadline now permits a peer exit before the caller exposes output.
    from src.providers.curl_types import connection_failure_trigger
    assert connection_failure_trigger(error.value) == "timeout_first_byte"


def test_first_byte_deadline_does_not_limit_stream_duration_or_later_gaps():
    instance = transport()
    body = b"data: first\n\ndata: second\n\n"
    with server(body, inter_event_delay=.75) as url:
        items = list(instance.stream_sse_data(url=url, headers={}, payload_json="{}",
                                             timeout_sec=3, first_byte_timeout_sec=.5))
    assert items[:2] == ["first", "second"]
    assert terminal(instance)["reason"] == "eof"


def test_first_byte_deadline_excludes_provider_queue_wait():
    instance = transport()
    @contextmanager
    def queued():
        time.sleep(.75)
        yield
    instance._provider_pressure_slot = queued
    with server(b"data: ready\n\n") as url:
        items = list(instance.stream_sse_data(url=url, headers={}, payload_json="{}",
                                             timeout_sec=3, first_byte_timeout_sec=.5))
    assert items[0] == "ready"
    assert terminal(instance)["queue_wait_ms"] >= 700


@pytest.mark.parametrize("first_delay", [0, 4])
def test_routed_stream_waits_for_upload_before_starting_first_byte_deadline(monkeypatch, first_delay):
    # Throttle real curl so that even a localhost upload outlasts the configured
    # first-byte timeout. --connect-to switches on the routed upload watchdog.
    # Leave room for curl's once-per-second upload progress updates.
    instance = transport()
    original = instance._build_curl_post_command
    with server(b"data: ready\n\n", first_delay=first_delay) as endpoint:
        port = urlsplit(endpoint).port
        url = "https://upload.example.test/responses"
        def command(**kwargs):
            cmd = original(**kwargs)
            cmd[cmd.index(url)] = endpoint
            return cmd + ["--limit-rate", "32k", "--header", "Expect:"]
        monkeypatch.setattr(instance, "_build_curl_post_command", command)
        attempt = RoutedAttempt(None, None, HttpsEgressRoute("upload.example.test", port), "upload-test")
        with attempt.activate():
            stream = instance.stream_sse_data(
                url=url, headers={}, payload_json="x" * 98_304,
                timeout_sec=5, first_byte_timeout_sec=1,
            )
            if first_delay:
                with pytest.raises(CurlTransportError, match="first-byte timeout after 1s"):
                    list(stream)
            else:
                assert list(stream)[0] == "ready"
    end = terminal(instance)
    if first_delay:
        assert end["reason"] == "first_byte_timeout"
        assert end["upload_completed_ms"] > 1_000
    else:
        assert end["first_byte_ms"] >= 1_000
