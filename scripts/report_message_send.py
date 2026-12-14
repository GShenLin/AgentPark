"""Report timings for one user send; prints metadata only, never message bodies."""
from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path


def read_trace(path: Path, trace_id: str):
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.endswith("\n"):
                # An active writer may not have published a complete JSONL record yet.
                break
            row = json.loads(line)
            if row.get("trace_id") == trace_id:
                yield row


def summarize(graph: Path, trace_id: str) -> dict:
    events = list(read_trace(graph / "runner.events.jsonl", trace_id))
    enqueue = next((row for row in events if row["event"] in {"emit_enqueued", "pending_enqueue_api"}), None)
    if not enqueue or "at_epoch_ms" not in enqueue:
        raise ValueError("No matching admission with a millisecond timestamp; send a new message with timing enabled")
    node_id = enqueue.get("from_id") or enqueue["node_id"]
    session_id = enqueue["session_id"]
    directory = graph / node_id
    if session_id != "default":
        directory /= Path("sessions") / session_id
    runtime_path = directory / "runtime_events.jsonl"
    runtime_events = list(read_trace(runtime_path, trace_id)) if runtime_path.exists() else []

    def first(rows, key):
        return next((row for row in rows if row["event"] == key), None)

    node_events = [row for row in events if row.get("node_instance_id") == node_id]
    stages = {
        "enqueued": enqueue,
        "executor_submitted": first(node_events, "executor_task_submitted"),
        "executor_entered": first(node_events, "node_dequeue"),
        "input_committed": first(node_events, "node_input_committed"),
        "agent_prepared": first(runtime_events, "agent_preparation"),
    }
    notices = [row for row in runtime_events if row["event"] == "runtime_notice"]
    for name, stage in (("responses_request_started", "openai_responses_request_start"),
                        ("curl_started", "curl_stream_process_started"),
                        ("first_stream_body_bytes", "curl_stream_first_byte")):
        stages[name] = next((row for row in notices if row["runtime_event"].get("stage") == stage), None)
    stages["first_output_delta"] = first(runtime_events, "node_first_output_delta")
    start = enqueue["at_epoch_ms"]
    points = {}
    for stage, row in stages.items():
        if row is None or "at_epoch_ms" not in row:
            points[stage] = None
        else:
            at = row["at_epoch_ms"]
            points[stage] = {
                "time": datetime.fromtimestamp(at / 1000).astimezone().isoformat(timespec="milliseconds"),
                "since_enqueued_ms": round(at - start, 3),
            }
    commit = stages["input_committed"]
    prep = stages["agent_prepared"]
    intervals = {}
    for name, first_stage, last_stage in (
        ("queue_and_scheduling", "enqueued", "executor_submitted"),
        ("executor_start", "executor_submitted", "executor_entered"),
        ("node_entry_to_commit", "executor_entered", "input_committed"),
        ("commit_to_provider_request", "input_committed", "responses_request_started"),
        ("provider_request_to_first_bytes", "responses_request_started", "first_stream_body_bytes"),
        ("first_bytes_to_first_text", "first_stream_body_bytes", "first_output_delta"),
    ):
        left, right = points[first_stage], points[last_stage]
        intervals[name] = round(right["since_enqueued_ms"] - left["since_enqueued_ms"], 3) if left and right else None
    return {"trace_id": trace_id, "node_id": node_id, "session_id": session_id,
            "admission_ms": enqueue["admission_ms"], "input_commit_ms": commit["duration_ms"] if commit else None,
            "agent_preparation_ms": prep["runtime_event"]["durations_ms"] if prep else None,
            "intervals_ms": intervals, "stages": points}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("graph", type=Path, help="Path to the graph directory containing runner.events.jsonl")
    parser.add_argument("trace_id")
    args = parser.parse_args()
    try:
        result = summarize(args.graph, args.trace_id)
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(1, f"Could not read send timing: {exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
