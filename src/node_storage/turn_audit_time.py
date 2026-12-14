"""Interpret audit timestamps as instants, including locally written naive logs."""
from datetime import datetime, timezone


def _parse_timestamp(value: str) -> datetime | None:
    if not value:
        return None
    # Runtime JSONL and message writers use the server's local wall clock.
    # Tool event_time fields already carry their UTC offset.
    return datetime.fromisoformat(value).astimezone()


def normalize_audit_timestamp(value: str) -> str:
    timestamp = _parse_timestamp(value)
    return timestamp.isoformat(timespec="microseconds") if timestamp is not None else ""


def audit_timestamp_key(value: str) -> tuple[bool, datetime]:
    timestamp = _parse_timestamp(value)
    # Missing timestamps remain explicitly unknown and sort after dated entries.
    return timestamp is None, timestamp or datetime.max.replace(tzinfo=timezone.utc)
