"""Per-attempt timings and terminal evidence for CurlHttpTransport streams."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
import time
import uuid

from src.providers.provider_runtime_events import emit_provider_runtime_notice


METRICS_MARKER = "__CURL_STREAM_METRICS__:"
METRICS_FORMAT = '%{stderr}\n' + METRICS_MARKER + (
    '{"http_code":"%{http_code}","request_bytes":%{size_request},"redirects":%{num_redirects},'
    '"connect_seconds":%{time_connect},'
    '"tls_seconds":%{time_appconnect},"first_byte_seconds":%{time_starttransfer},'
    '"total_seconds":%{time_total}}\n'
)

_METER_NUMBER = rb"\d+(?:\.\d+)?[kMGTPE]?"
_METER_TIME = rb"(?:--:--:--|(?:\d:)?\d{2}:\d{2}|\d{2}h \d{2}m|\d{1,2}d \d{2}h|>?\d+[dmy])"
# Curl can leave the Total, Spent and Left time columns blank.
_PROGRESS_ROW = re.compile(
    rb" *\d{1,3} +" + _METER_NUMBER + rb" +\d{1,3} +" + _METER_NUMBER
    + rb" +(\d{1,3}) +(" + _METER_NUMBER + rb")"
    + rb"(?: +" + _METER_NUMBER + rb"){2}"
    + rb"(?: +" + _METER_TIME + rb"){0,3} +" + _METER_NUMBER + rb" *"
)


class CurlUploadProgress:
    """Read curl's numeric progress meter from a separate file handle."""

    def __init__(self, output):
        self.output = output
        self.uploaded = None
        self.complete = False
        self.pending = b""

    def poll(self) -> bool:
        chunk = self.output.read()
        if not chunk:
            return False
        rows = (self.pending + chunk).replace(b"\r", b"\n").split(b"\n")
        tail = rows.pop()
        self.pending = tail[-256:]
        advanced = False
        for row in (*rows, tail):
            match = _PROGRESS_ROW.fullmatch(row)
            if match is None:
                continue
            percent, amount = match.groups()
            progress = int(percent), amount
            if progress != self.uploaded and amount != b"0":
                self.uploaded = progress
                advanced = True
            if progress[0] == 100:
                self.complete = True
                break
        return advanced


def read_stream_stderr(handle) -> tuple[str, dict]:
    handle.seek(0)
    text = handle.read().decode("utf-8", errors="replace")
    errors, metrics = [], {}
    for line in text.splitlines():
        if (_PROGRESS_ROW.fullmatch(line.encode("utf-8"))
                or line.startswith(("  % Total", "                                 Dload"))):
            continue
        if line.startswith(METRICS_MARKER):
            payload = line[len(METRICS_MARKER):]
            try:
                metrics = json.loads(payload)
                metrics["http_code"] = int(metrics["http_code"])
            except json.JSONDecodeError:
                errors.append("Invalid curl stream timing record: " + payload)
        else:
            errors.append(line)
    return "\n".join(errors).strip(), metrics


@dataclass
class CurlStreamDiagnostics:
    owner: object
    attempt_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started: float = field(default_factory=time.perf_counter)
    queued_at: float | None = None
    acquired_at: float | None = None
    process_started: float | None = None
    first_byte: float | None = None
    upload_completed_ms: float | None = None
    last_byte: float | None = None
    received_bytes: int = 0
    eof: bool = False
    reason: str = "consumer_closed"

    def emit(self, stage: str, **details) -> None:
        emit_provider_runtime_notice(
            getattr(self.owner, "tool_event_callback", None),
            provider=getattr(self.owner, "provider_name", "provider"),
            stage=stage, message=json.dumps({"attempt_id": self.attempt_id, **details}),
        )

    def process_ready(self) -> None:
        self.process_started = time.perf_counter()
        self.emit("curl_stream_process_started", queue_wait_ms=self.queue_wait_ms(),
                  process_launch_ms=self.ms(self.process_started - self.acquired_at))

    def queue_wait_ms(self) -> float | None:
        if self.queued_at is None or self.acquired_at is None:
            return None
        return self.ms(self.acquired_at - self.queued_at)

    def received(self, count: int, received_at: float) -> None:
        self.received_bytes += count
        self.last_byte = received_at
        if self.first_byte is None:
            self.first_byte = received_at
            self.emit("curl_stream_first_byte", elapsed_ms=self.ms(received_at - self.started))

    @staticmethod
    def ms(seconds: float) -> float:
        return round(seconds * 1000, 3)

    def finish(self, *, return_code: int | None, killed: bool, stderr: str, metrics: dict) -> None:
        now = time.perf_counter()
        self.emit("curl_stream_end", reason=self.reason, eof=self.eof, return_code=return_code,
                  killed=killed, stderr=stderr, curl_timings=metrics, received_bytes=self.received_bytes,
                  upload_completed_ms=self.upload_completed_ms,
                  elapsed_ms=self.ms(now - self.started),
                  queue_wait_ms=self.queue_wait_ms(),
                  first_byte_ms=None if self.first_byte is None else self.ms(self.first_byte - self.started),
                  receive_ms=None if self.first_byte is None or self.last_byte is None
                  else self.ms(self.last_byte - self.first_byte),
                  tail_wait_ms=None if self.last_byte is None else self.ms(now - self.last_byte))
