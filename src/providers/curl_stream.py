"""SSE process lifetime for CurlHttpTransport; not a separate HTTP client."""
import queue
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Iterable
from src.runtime_cancellation import CancellationRequested, raise_if_cancel_requested
from .curl_types import CurlResponse, CurlTransportError, CurlTransportTimeout, curl_exit_error
from .network_recovery import reconnect_stream_open
from .curl_stream_diagnostics import CurlStreamDiagnostics, CurlUploadProgress, METRICS_FORMAT, read_stream_stderr
from .platform_http_backend import get_platform_http_backend


class CurlStreamMixin:
    @reconnect_stream_open
    def _curl_post_sse_raw_lines(
        self, *, url: str, headers: dict, payload_json: str, timeout_sec: float,
        marker: str, yield_all_lines: bool = False, first_byte_timeout_sec: float | None = None,
    ) -> Iterable[CurlResponse | str]:
        idle_timeout = max(1, float(timeout_sec))
        first_timeout = idle_timeout if first_byte_timeout_sec is None else max(.001, float(first_byte_timeout_sec))
        connect_timeout = max(.001, min(15, first_timeout))
        backend = get_platform_http_backend()
        if backend is not None:
            from src.egress_contracts import take_curl_egress_args
            if take_curl_egress_args(url) is None:
                cancel_source = self._cancel_source()
                with self._provider_pressure_slot():
                    raise_if_cancel_requested(cancel_source)
                    yield from backend.stream_post_lines(
                        url=url,
                        headers=headers or {},
                        payload_json=payload_json,
                        timeout_sec=idle_timeout,
                        first_byte_timeout_sec=first_byte_timeout_sec,
                        yield_all_lines=yield_all_lines,
                        cancel_source=cancel_source,
                    )
                return
        payload_path, proc = "", None
        response_lines: list[str] = []
        status_code = None
        cancel_source = self._cancel_source()
        diagnostics = CurlStreamDiagnostics(self)
        work_dir = tempfile.TemporaryDirectory(prefix="agentpark-curl-sse-", ignore_cleanup_errors=True)
        stderr_path = Path(work_dir.name) / "stderr"
        response_headers = Path(work_dir.name) / "response-headers"
        stderr_file = stderr_path.open("w+b")
        progress_file = None
        pending = b""
        killed = False
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".json", delete=False) as temp_file:
                temp_file.write(payload_json)
                payload_path = temp_file.name
            cmd = self._build_curl_post_command(
                url=url, headers=headers, payload_path=payload_path, timeout_val=None,
                connect_timeout=connect_timeout, marker=marker, no_buffer=True, write_out=METRICS_FORMAT,
            )
            upload_progress = None
            cmd.extend(["--dump-header", str(response_headers)])
            if "--connect-to" in cmd:
                # The peer transport handles these same bytes but its upstream
                # upload can be slower. Use curl's numeric meter, never a trace.
                cmd.extend(["--no-silent", "--progress-meter"])
                progress_file = stderr_path.open("rb")
                upload_progress = CurlUploadProgress(progress_file)
            # A file keeps curl's diagnostic and progress writes from blocking.
            diagnostics.queued_at = time.perf_counter()
            diagnostics.emit("curl_stream_queued")
            with self._provider_pressure_slot():
                diagnostics.acquired_at = time.perf_counter()
                raise_if_cancel_requested(cancel_source)
                proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=stderr_file, bufsize=0,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                diagnostics.process_ready()
                if proc.stdout is None:
                    raise CurlTransportError("curl stdout pipe is unavailable")
                chunks: queue.Queue[tuple[bytes, float] | Exception | None] = queue.Queue()

                def read_stdout() -> None:
                    try:
                        while chunk := proc.stdout.read(65536):
                            chunks.put((chunk, time.perf_counter()))
                    except Exception as exc:
                        chunks.put(exc)
                    finally:
                        chunks.put(None)

                reader = threading.Thread(target=read_stdout, daemon=True, name="curl-sse-reader")
                reader.start()
                last_activity = time.monotonic()
                while True:
                    raise_if_cancel_requested(cancel_source)
                    waiting_for_first_byte = diagnostics.first_byte is None
                    uploading = bool(waiting_for_first_byte and upload_progress and not upload_progress.complete)
                    if uploading:
                        if upload_progress.poll():
                            last_activity = time.monotonic()
                        if upload_progress.complete:
                            uploading = False
                            diagnostics.upload_completed_ms = diagnostics.ms(time.perf_counter() - diagnostics.process_started)
                    active_timeout = first_timeout if waiting_for_first_byte and not uploading else idle_timeout
                    if time.monotonic() - last_activity >= active_timeout:
                        if uploading:
                            diagnostics.reason = "upload_timeout"
                            raise CurlTransportTimeout(
                                f"curl upload timeout after {idle_timeout:g}s without upload progress",
                                phase="upload",
                            )
                        first_byte_expired = waiting_for_first_byte and first_byte_timeout_sec is not None
                        diagnostics.reason = "first_byte_timeout" if first_byte_expired else "idle_timeout"
                        phase = "first-byte" if first_byte_expired else "idle"
                        raise CurlTransportTimeout(
                            f"curl {phase} timeout after {active_timeout:g}s without stream data",
                            phase="first_byte" if waiting_for_first_byte else "stream_idle",
                        )
                    try:
                        received = chunks.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    if received is None:
                        diagnostics.eof = True
                        break
                    if isinstance(received, Exception):
                        diagnostics.reason = "read_error"
                        raise CurlTransportError(f"curl stdout read failed: {received}") from received
                    chunk, received_at = received
                    last_activity = time.monotonic()
                    diagnostics.received(len(chunk), received_at)
                    pending += chunk
                    while b"\n" in pending:
                        raw_line, pending = pending.split(b"\n", 1)
                        line = raw_line.rstrip(b"\r").decode("utf-8")
                        response_lines.append(line)
                        if line.startswith("data:"):
                            yield line[5:].strip()
                        elif yield_all_lines and line.strip():
                            yield line.strip()
                try:
                    return_code = proc.wait(timeout=5)
                except subprocess.TimeoutExpired as exc:
                    diagnostics.reason = "exit_timeout"
                    raise CurlTransportError(f"curl exit timeout: {exc}") from exc
                stderr, metrics = read_stream_stderr(stderr_file)
                if "http_code" in metrics:
                    status_code = metrics["http_code"]
                if return_code != 0:
                    diagnostics.reason = "transport_error"
                    raise curl_exit_error(return_code, stderr, request_bytes=metrics.get("request_bytes"),
                                          redirects=metrics.get("redirects"),
                                          connect_seconds=metrics.get("connect_seconds"))
                if status_code is None:
                    diagnostics.reason = "missing_http_status"
                    raise CurlTransportError("missing HTTP status from curl: " + stderr)
                if not 200 <= status_code < 300:
                    # HTTP error bodies are not SSE and need no final newline.
                    if pending:
                        response_lines.append(pending.decode("utf-8"))
                    diagnostics.reason = "http_error"
                    yield CurlResponse(body="\n".join(response_lines), status_code=status_code,
                                       headers=self._read_response_headers(str(response_headers)))
                    return
                # EOF cannot turn an unfinished data line into a complete SSE
                # event. Check curl's terminal error first to retain its cause.
                if pending.strip():
                    diagnostics.reason = "truncated_line"
                    raise CurlTransportError(f"curl stream ended with an unterminated line ({len(pending)} bytes)")
                diagnostics.reason = "eof"
                yield CurlResponse(
                    body="\n".join(response_lines),
                    status_code=status_code,
                    headers=self._read_response_headers(str(response_headers)),
                )
        except CancellationRequested:
            diagnostics.reason = "cancelled"
            raise
        except CurlTransportError:
            if diagnostics.reason == "consumer_closed":
                diagnostics.reason = "transport_error"
            raise
        except Exception as exc:
            diagnostics.reason = "stream_error"
            raise CurlTransportError(str(exc)) from exc
        finally:
            try:
                if proc is not None and proc.poll() is None:
                    killed = True
                    proc.kill()
                    proc.wait(timeout=5)
                stderr, metrics = read_stream_stderr(stderr_file)
                diagnostics.finish(return_code=None if proc is None else proc.poll(),
                                   killed=killed, stderr=stderr, metrics=metrics)
            finally:
                if proc is not None and proc.stdout is not None:
                    proc.stdout.close()
                if progress_file is not None:
                    progress_file.close()
                stderr_file.close()
                work_dir.cleanup()
                work_dir.cleanup()
                self._remove_temp_payload(payload_path)
