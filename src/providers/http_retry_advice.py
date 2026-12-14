"""Upstream instructions for retrying an HTTP request."""
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
from typing import Mapping


@dataclass(frozen=True)
class HttpRetryAdvice:
    forbidden: bool = False
    delay_seconds: float | None = None

    @classmethod
    def from_headers(cls, headers: Mapping[str, str]) -> "HttpRetryAdvice":
        values = {k.lower(): v.strip() for k, v in headers.items()}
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


def _nonnegative_number(raw: str) -> float | None:
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) and value >= 0 else None
