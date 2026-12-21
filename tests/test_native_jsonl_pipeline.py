from __future__ import annotations

import json
import os

import pytest

from src.native import jsonl as native_jsonl
from src.node_storage import node_conversation_usage as usage_store
from src.node_storage import node_memory_conversation as conv
from src.node_storage.node_memory_records import read_jsonl_records_for_roles, read_record_ids


def _write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")


def test_native_jsonl_is_available():
    assert native_jsonl.is_available() is True


def test_message_index_matches_python_fallback_and_handles_incremental_append_and_rewrite(tmp_path):
    from nodes.agent_message_adapter import build_response_metadata_message

    path = tmp_path / "messages.jsonl"
    legacy_result = {"response": "", "response_metadata": {"runtime_tool_calls": [{"output": "中文输出"}]}}
    legacy_text = json.dumps(legacy_result, ensure_ascii=False)
    legacy_meta = build_response_metadata_message(legacy_result, scope="final_assistant", target_message_id="a1")

    initial = [
        {"id": "u1", "role": "user", "parts": [{"type": "text", "text": "你好，帮我排查性能"}], "created_at": "2026-12-21T00:00:00Z"},
        {"id": "t1", "role": "tool", "parts": [{"type": "tool_call", "name": "read_file", "output": "x" * 4096}, {"type": "tool_call", "name": "grep"}], "created_at": "2026-12-21T00:00:01Z"},
        {"id": "a1", "role": "assistant", "parts": [{"type": "text", "text": legacy_text}], "created_at": "2026-12-21T00:00:02Z"},
        legacy_meta,
    ]
    _write_jsonl(path, initial)

    conv._file_index.cache_clear()
    st = os.stat(path)
    native_rows = conv._file_index(str(path), st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    python_rows = conv._file_index._scan_python(str(path), st.st_size, st.st_mtime_ns, st.st_ctime_ns).records
    assert native_rows == python_rows

    # Append more lines and verify incremental mode triggers and matches full Python scan.
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"id": "t2", "role": "tool", "parts": [{"type": "tool_call", "name": "run"}], "created_at": "2026-12-21T00:00:03Z"}, ensure_ascii=False) + "\n")
        handle.write(json.dumps({"id": "a2", "role": "assistant", "parts": [{"type": "text", "text": "完成！"}], "created_at": "2026-12-21T00:00:04Z"}, ensure_ascii=False) + "\n")

    st2 = os.stat(path)
    native_after = conv._file_index(str(path), st2.st_size, st2.st_mtime_ns, st2.st_ctime_ns)
    python_after = conv._file_index._scan_python(str(path), st2.st_size, st2.st_mtime_ns, st2.st_ctime_ns).records
    assert native_after == python_after
    assert len(native_after) == 6

    # Overwrite with a LARGER completely different file (prefix mismatch must invalidate incremental scan).
    rewritten = [
        {"id": f"new-{i}", "role": "user" if i % 2 == 0 else "assistant", "parts": [{"type": "text", "text": "重写内容" * 30}], "created_at": "2026-12-21T00:01:00Z"}
        for i in range(20)
    ]
    _write_jsonl(path, rewritten)
    st3 = os.stat(path)
    assert st3.st_size > st2.st_size
    native_rewritten = conv._file_index(str(path), st3.st_size, st3.st_mtime_ns, st3.st_ctime_ns)
    python_rewritten = conv._file_index._scan_python(str(path), st3.st_size, st3.st_mtime_ns, st3.st_ctime_ns).records
    assert native_rewritten == python_rewritten
    assert [r.record_id for r in native_rewritten] == [f"new-{i}" for i in range(20)]


def test_usage_scanner_incremental_append_and_reset(tmp_path):
    path = tmp_path / "runtime_events.jsonl"
    notice1 = {
        "ts": "2026-12-21T10:00:00+08:00",
        "trace_id": "trace-1",
        "runtime_event": {
            "type": "runtime_notice",
            "provider": "openai",
            "stage": "provider_request_completed",
            "message": json.dumps({"request_index": 1, "usage": {"input_tokens": 120, "output_tokens": 30}}),
        },
    }
    noise = {"ts": "2026-12-21T10:00:01+08:00", "trace_id": "trace-1", "runtime_event": {"type": "tool_call_end", "result": "y" * 2048}}
    _write_jsonl(path, [noise, notice1, noise])

    usage_store._usage_index.cache_clear()
    first = usage_store.conversation_token_usage(str(tmp_path))
    assert first["trace-1"]["input_tokens"]["total"] == 120
    assert first["trace-1"]["output_tokens"]["total"] == 30

    # Appending non-usage noise should take the incremental zero-match fast path.
    with path.open("a", encoding="utf-8") as handle:
        for _ in range(5):
            handle.write(json.dumps(noise) + "\n")
    after_noise = usage_store.conversation_token_usage(str(tmp_path))
    assert after_noise == first

    # Appending a new usage notice should increment only trace-1.
    notice2 = {
        "ts": "2026-12-21T10:00:05+08:00",
        "trace_id": "trace-1",
        "runtime_event": {
            "type": "runtime_notice",
            "provider": "openai",
            "stage": "provider_request_completed",
            "message": json.dumps({"request_index": 2, "usage": {"input_tokens": 80, "output_tokens": 20}}),
        },
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(notice2) + "\n")
    after_notice = usage_store.conversation_token_usage(str(tmp_path))
    assert after_notice["trace-1"]["input_tokens"]["total"] == 200
    assert after_notice["trace-1"]["output_tokens"]["total"] == 50
    assert after_notice["trace-1"]["model_round_count"] == 2


def test_native_record_ids_role_filter_and_tail_lines(tmp_path):
    path = tmp_path / "records.jsonl"
    rows = [
        {"id": "u1", "role": "user", "parts": [{"type": "text", "text": "hi"}]},
        {"id": "t1", "role": "tool", "parts": [{"type": "tool_call", "name": "ls"}]},
        {"role": "assistant", "id": "a1", "parts": [{"type": "text", "text": "ok"}]},
        {"id": "m1", "role": "metadata", "parts": []},
        {"id": "a2", "role": "assistant", "parts": [{"type": "text", "text": "done"}]},
    ]
    _write_jsonl(path, rows)

    assert read_record_ids(str(path)) == {"u1", "t1", "a1", "m1", "a2"}
    dialogue = list(read_jsonl_records_for_roles(str(path), {"user", "assistant"}))
    assert [r["id"] for r in dialogue] == ["u1", "a1", "a2"]

    tail = native_jsonl.read_jsonl_tail_lines(str(path), 2)
    assert [json.loads(line)["id"] for line in tail] == ["a2", "m1"]

    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"id": "ok"}\nnot-json\n', encoding="utf-8")
    with pytest.raises(ValueError, match="invalid JSONL"):
        read_record_ids(str(bad))
