from __future__ import annotations

from typing import Any


def billing_task_id(record: dict[str, Any]) -> str:
    source = record.get("source")
    request_id = record.get("requestId")
    if source == "agent_node":
        trace = record.get("taskId")
        if isinstance(trace, str) and trace:
            return f"agent:{trace}"
        # Older Agent usage rows used agent:<trace>[:context]:<request index>.
        if isinstance(request_id, str) and request_id.startswith("agent:"):
            trace, delimiter, index = request_id.removeprefix("agent:").rpartition(":")
            trace = trace.removesuffix(":context")
            if delimiter and trace and index.isascii() and index.isdecimal():
                return f"agent:{trace}"
        return "unattributed"
    if isinstance(request_id, str) and request_id:
        return f"gateway:{request_id}"
    return "unattributed"
