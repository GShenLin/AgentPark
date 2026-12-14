from datetime import datetime, timedelta, timezone

import pytest

from src.web_backend.turn_audit_projection import project_turn_detail
from src.web_backend.turn_audit_query import _Turn
from src.node_storage.turn_audit_time import audit_timestamp_key, normalize_audit_timestamp


def test_timeline_interleaves_mixed_timestamps_before_run_completion(tmp_path):
    start = datetime(2026, 12, 2, 10, 2, 56).astimezone()

    def wall(seconds):
        return (start + timedelta(seconds=seconds)).replace(tzinfo=None).isoformat(sep=" ")

    def instant(seconds, offset):
        return (start + timedelta(seconds=seconds)).astimezone(timezone(timedelta(hours=offset))).isoformat()

    records = [{
        "ts": wall(1), "event": "runtime_notice",
        "runtime_event": {"type": "runtime_notice", "stage": "provider_request_summary",
                          "message": {"request_index": 1}},
    }]
    # Different UTC offsets deliberately reverse the lexical order of the tools.
    for index, offset in [(1, 8), (2, -5)]:
        for event, seconds in [("tool_call_start", index * 2), ("tool_call_end", index * 2 + 1)]:
            records.append({
                "ts": wall(seconds), "event": event,
                "runtime_event": {"call_id": f"call-{index}", "name": f"tool-{index}",
                                  "event_time": instant(seconds, offset), "status": "completed"},
            })
    records.append({
        "ts": wall(6), "event": "server_tool_activity",
        "runtime_event": {"call_id": "server-call", "tool_type": "web_search", "status": "completed"},
    })
    # A partial log without a start event still has a real completion timestamp.
    records.append({
        "ts": wall(7), "event": "tool_call_end",
        "runtime_event": {"call_id": "end-only", "name": "end-only", "status": "completed"},
    })
    turn = _Turn(
        trace_id="trace", graph_id="default", node_id="Agent21", session_id="default",
        conversation_dir=str(tmp_path), started_at=wall(0), completed_at=wall(8),
        records=records, local_call_ids={"call-1", "call-2", "end-only"},
    )
    messages = [{
        "id": "answer", "role": "assistant", "created_at": instant(8, 0),
        "parts": [{"type": "text", "text": "完成"}],
    }]
    detail = project_turn_detail(turn, messages, {})
    assert [entry["id"] for entry in detail["timeline"]] == [
        "run-start:trace", "model:1", "tool:call-1", "tool:call-2",
        "tool:server-call", "tool:end-only", "message:answer", "run-end:trace",
    ]
    assert [call["call_id"] for call in detail["tool_calls"]] == ["call-1", "call-2", "end-only"]
    assert all(datetime.fromisoformat(entry["at"]).tzinfo for entry in detail["timeline"])
    assert records[1]["runtime_event"]["event_time"] == instant(2, 8)


def test_audit_timestamp_keys_compare_instants_and_keep_microseconds():
    before = "2026-12-02T10:03:05.182078+08:00"
    same = "2026-12-02T02:03:05.182078Z"
    after = "2026-12-01T21:03:05.182079-05:00"
    assert audit_timestamp_key(before) == audit_timestamp_key(same)
    assert audit_timestamp_key(before) < audit_timestamp_key(after)
    assert datetime.fromisoformat(normalize_audit_timestamp(before)).microsecond == 182078
    assert normalize_audit_timestamp("") == ""
    assert audit_timestamp_key("") > audit_timestamp_key(after)


@pytest.mark.parametrize("value", ["not-a-date", "2026-13-02T10:00:00+08:00"])
def test_invalid_audit_timestamp_is_not_replaced_with_a_default(value):
    with pytest.raises(ValueError):
        normalize_audit_timestamp(value)
