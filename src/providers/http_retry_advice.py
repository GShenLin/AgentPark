"""Upstream HTTP retry instructions, status-code gating, and capped jittered backoff."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
import random
from typing import Mapping

RETRYABLE_HTTP_STATUS_CODES = frozenset({408, 409, 429, 500, 502, 503, 504})
DEFAULT_MAX_RETRY_DELAY_SECONDS = 60.0


@dataclass(frozen=True)
class HttpRetryAdvice:
    forbidden: bool = False
    delay_seconds: float | None = None

    @classmethod
    def from_headers(cls, headers: Mapping[str, str]) -> "HttpRetryAdvice":
        values = {str(k).lower(): str(v).strip() for k, v in (headers or {}).items()}
        forbidden = values.get("x-should-retry", "").lower() == "false"
        seconds = _nonnegative_number(values.get("retry-after-ms", ""))
        if seconds is not None:
            return cls(forbidden, seconds / 1000)
        raw = values.get("retry-after", "")
        seconds = _nonnegative_number(raw)
        if seconds is None and raw:
            try:
                when = parsedate_to_datetime(raw)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                seconds = max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
            except (ValueError, TypeError, OverflowError):
                pass  # Invalid dates supply no scheduling instruction.
        return cls(forbidden, seconds)

    @property
    def allows_immediate_replay(self) -> bool:
        return not self.forbidden and not self.delay_seconds

    def permits_retry_within(self, max_delay_seconds: float) -> bool:
        return not self.forbidden and (self.delay_seconds is None or self.delay_seconds <= max_delay_seconds)


def extract_retry_advice(error: BaseException) -> HttpRetryAdvice:
    advice = getattr(error, "retry_advice", None)
    if isinstance(advice, HttpRetryAdvice):
        return advice
    headers = getattr(error, "headers", None)
    if isinstance(headers, Mapping):
        return HttpRetryAdvice.from_headers(headers)
    return HttpRetryAdvice()


def is_retryable_http_status(status_code: int) -> bool:
    return int(status_code or 0) in RETRYABLE_HTTP_STATUS_CODES


def compute_retry_delay(
    error: BaseException,
    *,
    base_delay: float,
    attempt: int,
    max_delay: float = DEFAULT_MAX_RETRY_DELAY_SECONDS,
    jitter: bool = True,
) -> tuple[bool, float]:
    """Unified provider retry decision: status-code gating + Retry-After + capped jittered backoff."""
    status_code = getattr(error, "status_code", None)
    advice = extract_retry_advice(error)
    if advice.forbidden:
        return False, 0.0
    if isinstance(status_code, int) and status_code > 0:
        if not is_retryable_http_status(status_code):
            return False, 0.0
    if not advice.permits_retry_within(max_delay):
        return False, 0.0

    exp_delay = min(max_delay, max(0.0, float(base_delay)) * (2 ** max(0, int(attempt))))
    if jitter and exp_delay > 0:
        exp_delay = min(max_delay, exp_delay * random.uniform(0.75, 1.25))
    if advice.delay_seconds is not None:
        return True, min(max_delay, max(exp_delay, advice.delay_seconds))
    return True, exp_delay


def _nonnegative_number(raw: str) -> float | None:
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


__all__ = [
    "DEFAULT_MAX_RETRY_DELAY_SECONDS",
    "HttpRetryAdvice",
    "RETRYABLE_HTTP_STATUS_CODES",
    "compute_retry_delay",
    "extract_retry_advice",
    "is_retryable_http_status",
]
