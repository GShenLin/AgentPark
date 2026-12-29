import base64
import os
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlparse
from typing import Iterable
import asyncio
from pathlib import Path
from .curl_types import CurlResponse, CurlTransportError, CurlHttpError, CurlTransportTimeout, curl_exit_error
from .network_recovery import reconnect_request
from .curl_stream import CurlStreamMixin
from .curl_tunnel import CurlTunnelMixin
from .curl_proxy import CurlProxyPolicy
from .platform_http_backend import get_platform_http_backend, register_platform_http_backend

from src.runtime_cancellation import CancellationRequested, raise_if_cancel_requested


class CurlHttpTransport(CurlStreamMixin, CurlTunnelMixin, CurlProxyPolicy):
    provider_id: str = ""

    def execute_cli(self, arguments, *, report_seconds=15, cancel_event=None):
        """Run an explicitly requested curl CLI operation with soft reporting waits."""
        from src.tool_contracts import report_tool_progress
        command = [self._curl_executable(), *arguments]
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        started = time.monotonic()
        report_due = started + report_seconds if report_seconds and report_seconds > 0 else None
        try:
            while True:
                raise_if_cancel_requested(cancel_event)
                now = time.monotonic()
                if report_due is not None and now >= report_due:
                    report_tool_progress({"phase": "curl_request", "pid": proc.pid,
                                          "elapsed_seconds": round(now - started, 3)}, request_report=True)
                    report_due = None
                try:
                    stdout, stderr = proc.communicate(timeout=.05)
                    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()

    _GENERIC_HTTP_MARKER = "__AGENTPARK_HTTP_CODE__:"

    @staticmethod
    def cookie_header(cookie_file: str, url: str) -> str:
        """Select curl's persisted cookies for the WebSocket upgrade at this URL."""
        from http.cookiejar import MozillaCookieJar
        jar = MozillaCookieJar(cookie_file)
        if not os.path.exists(cookie_file):
            return ""
        # curl writes session cookies with expiry 0; CookieJar otherwise drops them.
        jar.load(ignore_discard=True, ignore_expires=True)
        target = urlparse(url)
        host, path = target.hostname or "", target.path or "/"
        selected = []
        for cookie in jar:
            if cookie.expires not in (None, 0) and cookie.expires <= time.time():
                continue
            domain = cookie.domain.lstrip(".")
            if host != domain and not (cookie.domain_specified and host.endswith("." + domain)):
                continue
            if cookie.secure and target.scheme not in {"https", "wss"}:
                continue
            if path != cookie.path and not path.startswith(cookie.path.rstrip("/") + "/"):
                continue
            selected.append(cookie)
        return "; ".join(f"{c.name}={c.value}" for c in sorted(selected, key=lambda c: -len(c.path)))

    @reconnect_request
    def request(self, *, url: str, method: str = "GET", headers: dict | None = None,
                body: bytes | None = None, timeout_sec: float = 60,
                connect_timeout: float = 15, follow_redirects: bool = True,
                trust_env: bool = True, cookie_file: str | None = None,
                max_response_bytes: int | None = None, cancel_event=None,
                revocation_best_effort: bool = False, ca_file: str | None = None,
                pinned_spki_sha256: bytes | None = None,
                output_file: Path | None = None) -> CurlResponse:
        """One binary-safe HTTP exchange; HTTP status is returned, never retried."""
        if urlparse(url).scheme not in {"http", "https"}:
            raise ValueError("curl transport only accepts HTTP/HTTPS URLs")
        if not method.isalpha():
            raise ValueError("Invalid HTTP method")
        if body is not None and not isinstance(body, bytes):
            raise TypeError("HTTP body must be bytes")
        if pinned_spki_sha256 is not None:
            if not isinstance(pinned_spki_sha256, bytes) or len(pinned_spki_sha256) != 32:
                raise ValueError("Expected a SHA-256 public key digest")
            if urlparse(url).scheme != "https" or follow_redirects or ca_file is not None:
                raise ValueError("Pinned TLS requires HTTPS without redirects or a CA override")
        if ca_file is not None:
            if urlparse(url).scheme != "https":
                raise ValueError("A CA file requires an HTTPS URL")
            if not Path(ca_file).is_file():
                raise FileNotFoundError(ca_file)
        timeout_sec = max(.001, float(timeout_sec))
        backend = get_platform_http_backend()
        if backend is not None:
            from src.egress_contracts import take_curl_egress_args
            egress_args = take_curl_egress_args(url)
            if egress_args is None:
                with self._provider_pressure_slot():
                    return backend.request(
                        url=url,
                        method=method.upper(),
                        headers=headers,
                        body=body,
                        timeout_sec=timeout_sec,
                        connect_timeout=min(connect_timeout, timeout_sec),
                        follow_redirects=follow_redirects,
                        trust_env=trust_env,
                        cookie_file=cookie_file,
                        max_response_bytes=max_response_bytes,
                        cancel_event=cancel_event,
                        cancel_source=self._cancel_source(),
                        ca_file=ca_file,
                        pinned_spki_sha256=pinned_spki_sha256,
                        output_file=output_file,
                    )
        # On Windows, a killed curl.exe may hold body/header handles for a few ms;
        # never let temp-dir cleanup raise PermissionError and mask CancellationRequested.
        with tempfile.TemporaryDirectory(prefix="agentpark-curl-", ignore_cleanup_errors=True) as folder:
            root = Path(folder)
            output, response_headers = root / "body", root / "headers"
            cmd = [self._curl_executable(), "--disable", "--silent", "--show-error",
                   "--globoff", "--proto", "=http,https", "--proto-redir", "=http,https",
                   "--max-time", str(timeout_sec), "--connect-timeout", str(min(connect_timeout, timeout_sec)),
                   "--output", str(output), "--dump-header", str(response_headers),
                   "--write-out", "%{http_code} %{size_request} %{num_redirects} %{time_connect}"]
            if headers:
                header_lines = []
                for name, value in headers.items():
                    if any(c in str(name) + str(value) for c in "\r\n\x00"):
                        raise ValueError("Invalid HTTP header")
                    header_lines.append(f"{name}: {value}")
                (root / "request-headers").write_text("\n".join(header_lines), encoding="utf-8")
                cmd += ["--header", "@" + str(root / "request-headers")]
            from src.egress_contracts import take_curl_egress_args
            egress_args = take_curl_egress_args(url)
            if follow_redirects and egress_args is None:
                cmd += ["--location", "--max-redirs", "10"]
            if ca_file is not None:
                cmd += ["--cacert", str(Path(ca_file).resolve())]
            if pinned_spki_sha256 is not None:
                pin = base64.b64encode(pinned_spki_sha256).decode("ascii")
                cmd += ["--insecure", "--pinnedpubkey", "sha256//" + pin]
            use_best_effort = revocation_best_effort or (trust_env and self._windows_proxy_active(url))
            if use_best_effort and os.name == "nt":
                # Private CAs or proxied Windows Schannel connections may not reach CRL/OCSP directly.
                # Still verify chain, hostname, and any reachable revocation information.
                cmd += ["--ssl-revoke-best-effort"]
            if egress_args is not None:
                cmd += egress_args
            elif not trust_env or self._url_is_loopback(url):
                cmd += ["--noproxy", "*"]
            else:
                cmd += self._curl_proxy_args(url)
            if cookie_file is not None:
                cmd += ["--cookie", cookie_file, "--cookie-jar", cookie_file]
            if max_response_bytes is not None:
                cmd += ["--max-filesize", str(max_response_bytes)]
            if body is not None:
                (root / "request-body").write_bytes(body)
                cmd += ["--data-binary", "@" + str(root / "request-body")]
            if method.upper() == "HEAD":
                cmd += ["--head"]
            elif (method.upper() not in {"GET", "POST"}
                  or (method.upper() == "POST" and body is None)
                  or (method.upper() == "GET" and body is not None)):
                cmd += ["--request", method.upper()]
            cmd += ["--url", url]
            proc = None
            try:
                with self._provider_pressure_slot():
                    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
                    deadline = time.monotonic() + timeout_sec + 5
                    while True:
                        raise_if_cancel_requested(cancel_event)
                        raise_if_cancel_requested(self._cancel_source())
                        if time.monotonic() >= deadline:
                            raise CurlTransportTimeout("curl request timed out", phase="request")
                        try:
                            stdout, stderr = proc.communicate(timeout=.05)
                            break
                        except subprocess.TimeoutExpired:
                            continue
                metrics = stdout.decode("ascii").split()
                if proc.returncode:
                    size = redirects = connect_seconds = None
                    if len(metrics) == 4:
                        size, redirects, connect_seconds = int(metrics[1]), int(metrics[2]), float(metrics[3])
                    raise curl_exit_error(proc.returncode, stderr.decode("utf-8", errors="replace").strip(),
                                          request_bytes=size, redirects=redirects, connect_seconds=connect_seconds)
                status = self._parse_curl_status(metrics[0] if metrics else "")
                if output_file is not None and status == 200:
                    # Callers own the staging path. It may live on a different drive.
                    import shutil
                    if max_response_bytes is not None and output.stat().st_size > max_response_bytes:
                        raise CurlTransportError("HTTP response exceeds size limit")
                    shutil.copyfile(output, output_file)
                    return CurlResponse("", status, self._read_response_headers(str(response_headers)))
                if max_response_bytes is not None and output.stat().st_size > max_response_bytes:
                    raise CurlTransportError("HTTP response exceeds size limit")
                data = output.read_bytes()
                if max_response_bytes is not None and len(data) > max_response_bytes:
                    raise CurlTransportError("HTTP response exceeds size limit")
                return CurlResponse(data.decode("utf-8", errors="replace"), status,
                                    self._read_response_headers(str(response_headers)), data)
            except OSError as exc:
                raise CurlTransportError(str(exc)) from exc
            finally:
                if proc is not None:
                    if proc.poll() is None:
                        proc.kill()
                    proc.communicate()

    async def request_async(self, **kwargs) -> CurlResponse:
        """Cancel and reap the curl process before releasing an async caller."""
        cancelled = threading.Event()
        task = asyncio.create_task(asyncio.to_thread(self.request, cancel_event=cancelled, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled.set()
            try:
                await task
            except (CancellationRequested, CurlTransportError):
                pass
            raise

    def post_json_response(
        self,
        *,
        url: str,
        headers: dict,
        payload_json: str,
        timeout_sec: float,
    ) -> CurlResponse:
        return self._curl_post_once_raw(
            url=url,
            headers=headers,
            payload_json=payload_json,
            timeout_sec=timeout_sec,
            marker=self._GENERIC_HTTP_MARKER,
        )

    def stream_sse_data(
        self,
        *,
        url: str,
        headers: dict,
        payload_json: str,
        timeout_sec: float,
        first_byte_timeout_sec: float | None = None,
    ) -> Iterable[CurlResponse | str]:
        return self._curl_post_sse_raw_lines(
            url=url,
            headers=headers,
            payload_json=payload_json,
            timeout_sec=timeout_sec,
            marker=self._GENERIC_HTTP_MARKER,
            first_byte_timeout_sec=first_byte_timeout_sec,
        )

    @staticmethod
    def _curl_executable() -> str:
        configured = str(os.environ.get("AGENTPARK_CURL_EXECUTABLE") or "").strip()
        if configured:
            return configured
        return "curl.exe" if os.name == "nt" else "curl"

    @staticmethod
    def register_platform_backend(backend) -> None:
        register_platform_http_backend(backend)

    def _cancel_source(self):
        return getattr(self, "cancel_event", None) or getattr(self, "cancel_check", None)

    @contextmanager
    def _provider_pressure_slot(self):
        from src.providers.provider_pressure import get_provider_pressure_manager, provider_id_for
        provider_id = provider_id_for(self)
        if provider_id == "<unknown>":
            yield
            return
        with get_provider_pressure_manager().acquire(provider_id, cancel_source=self._cancel_source()):
            yield

    def _curl_get_bytes_raw(self, *, url: str, timeout_sec: float) -> bytes:
        return self.request(url=url, timeout_sec=timeout_sec).content

    def _curl_get_text_once_raw(self, *, url: str, headers: dict, timeout_sec: float, marker: str) -> CurlResponse:
        return self.request(url=url, headers=headers, timeout_sec=timeout_sec)

    def _curl_post_once_raw(
        self,
        *,
        url: str,
        headers: dict,
        payload_json: str,
        timeout_sec: float,
        marker: str,
        no_buffer: bool = False,
    ) -> CurlResponse:
        return self.request(url=url, method="POST", headers=headers, body=payload_json.encode("utf-8"), timeout_sec=timeout_sec)


    @staticmethod
    def _parse_curl_status(status_text: str) -> int:
        try:
            return int(str(status_text or "").strip())
        except Exception as exc:
            raise CurlTransportError(f"invalid HTTP status from curl: {status_text}") from exc

    @staticmethod
    def _remove_temp_payload(payload_path: str) -> None:
        if not payload_path:
            return
        try:
            os.remove(payload_path)
        except Exception:
            pass

    @staticmethod
    def _read_response_headers(header_path: str) -> dict[str, str]:
        if not header_path or not os.path.isfile(header_path):
            return {}
        try:
            with open(header_path, "r", encoding="iso-8859-1") as handle:
                text = handle.read()
        except OSError:
            return {}
        blocks = [block for block in text.replace("\r\n", "\n").split("\n\n") if block.strip()]
        for block in reversed(blocks):
            lines = [line.strip() for line in block.splitlines() if line.strip()]
            if not lines or not lines[0].upper().startswith("HTTP/"):
                continue
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" not in line:
                    continue
                key, value = line.split(":", 1)
                headers[key.strip().lower()] = value.strip()
            return headers
        return {}

    @classmethod
    def _windows_proxy_active(cls, url: str) -> bool:
        if os.name != "nt" or cls._url_is_loopback(url):
            return False
        if cls._curl_proxy_args(url):
            return True
        return any(str(os.environ.get(k) or "").strip() for k in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"))

    @classmethod
    def _build_curl_post_command(cls, *, url, headers, payload_path, timeout_val, connect_timeout,
                                marker, no_buffer, write_out: str | None = None):
        from src.egress_contracts import take_curl_egress_args
        egress_args = take_curl_egress_args(url)
        cmd = [
            cls._curl_executable(),
            "--disable",
            "--silent",
            "--show-error",
            "--globoff",
            "--proto", "=http,https",
            "--proto-redir", "=http,https",
            "--connect-timeout",
            str(connect_timeout),
            "-X",
            "POST",
            str(url),
        ]
        if egress_args is None:
            cmd.extend(["--location", *cls._curl_proxy_args(str(url))])
            if cls._windows_proxy_active(str(url)):
                cmd.append("--ssl-revoke-best-effort")
        else:
            cmd.extend(egress_args)
        if no_buffer:
            cmd.append("--no-buffer")
        if timeout_val is not None:
            cmd.extend(["--max-time", str(timeout_val)])
        for key, value in (headers or {}).items():
            cmd.extend(["-H", f"{key}: {value}"])
        cmd.extend(["--data-binary", f"@{payload_path}", "-w",
                    write_out if write_out is not None else f"\n{marker}%{{http_code}}"])
        return cmd
