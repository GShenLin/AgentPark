"""Persist connection failures without logging tickets, SDP or credentials."""
from __future__ import annotations

import traceback

from src.runtime_supervision import runtime_supervisor
from .coordinator_connection import failure_summary


def record_failure(event: str, error: BaseException, **fields) -> None:
    if isinstance(error, BaseExceptionGroup):
        for cause in error.exceptions:
            record_failure(event, cause, **fields)
        return
    runtime_supervisor.record(
        event, level="error", **fields,
        error_type=type(error).__name__,
        error=failure_summary(error),
        # Traceback frames identify the failing await without serializing inputs
        # embedded in validation or third-party exception messages.
        traceback="".join(traceback.format_tb(error.__traceback__)),
        cause_type=type(error.__cause__).__name__ if error.__cause__ else None,
        cause_traceback="".join(traceback.format_tb(error.__cause__.__traceback__)) if error.__cause__ else "",
    )
