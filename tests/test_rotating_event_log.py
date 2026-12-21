from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

from src.native import jsonl as native_jsonl
from src.node_storage.rotating_event_log import RotatingAsyncEventLog


def test_native_append_jsonl_batch_rotating_caps_backups(tmp_path):
    assert native_jsonl.append_jsonl_batch_rotating is not None
    log_path = tmp_path / "runner.events.jsonl"

    # Write 5 chunks of ~400 bytes each with max_bytes=500, backup_count=2
    for i in range(5):
        payload = (json.dumps({"seq": i, "pad": "x" * 380}) + "\n").encode("utf-8")
        native_jsonl.append_jsonl_batch_rotating(str(log_path), payload, 500, 2)

    assert log_path.exists()
    assert (tmp_path / "runner.events.jsonl.1").exists()
    assert (tmp_path / "runner.events.jsonl.2").exists()
    assert not (tmp_path / "runner.events.jsonl.3").exists()

    active = [json.loads(line)["seq"] for line in log_path.read_text(encoding="utf-8").splitlines()]
    b1 = [json.loads(line)["seq"] for line in (tmp_path / "runner.events.jsonl.1").read_text(encoding="utf-8").splitlines()]
    b2 = [json.loads(line)["seq"] for line in (tmp_path / "runner.events.jsonl.2").read_text(encoding="utf-8").splitlines()]
    assert active == [4]
    assert b1 == [3]
    assert b2 == [2]


def test_rotating_async_event_log_coalesces_parallel_bursts_and_rotates(tmp_path):
    log_path = tmp_path / "runtime.events.jsonl"
    writer = RotatingAsyncEventLog(
        max_bytes=4096,
        backup_count=2,
        flush_interval_seconds=0.01,
        batch_lines=32,
    )
    try:
        def emit(i: int) -> None:
            writer.enqueue(str(log_path), {"index": i, "msg": "事件内容" * 8})

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(emit, range(120)))

        assert writer.flush(timeout=5.0) is True
        assert writer.flush_error_count == 0
    finally:
        writer.close(timeout=5.0)

    # All surviving files must be valid UTF-8 JSONL with bounded backup count.
    assert log_path.exists()
    assert not (tmp_path / "runtime.events.jsonl.3").exists()
    seen: list[int] = []
    for candidate in (log_path, tmp_path / "runtime.events.jsonl.1", tmp_path / "runtime.events.jsonl.2"):
        if candidate.exists():
            for line in candidate.read_text(encoding="utf-8").splitlines():
                seen.append(json.loads(line)["index"])
    assert len(seen) > 0
    assert len(seen) == len(set(seen))


def test_rotating_async_event_log_python_fallback_matches_rotation_contract(tmp_path, monkeypatch):
    monkeypatch.setattr(native_jsonl, "append_jsonl_batch_rotating", None)
    log_path = tmp_path / "runner.events.jsonl"
    writer = RotatingAsyncEventLog(max_bytes=300, backup_count=2, flush_interval_seconds=0.005)
    try:
        for i in range(4):
            writer.enqueue(str(log_path), {"seq": i, "pad": "y" * 240})
            assert writer.flush(timeout=3.0) is True
    finally:
        writer.close(timeout=3.0)

    assert [json.loads(l)["seq"] for l in log_path.read_text(encoding="utf-8").splitlines()] == [3]
    assert [json.loads(l)["seq"] for l in (tmp_path / "runner.events.jsonl.1").read_text(encoding="utf-8").splitlines()] == [2]
    assert [json.loads(l)["seq"] for l in (tmp_path / "runner.events.jsonl.2").read_text(encoding="utf-8").splitlines()] == [1]
    assert not (tmp_path / "runner.events.jsonl.3").exists()
