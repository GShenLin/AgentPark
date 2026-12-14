import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from src.node_storage import state_store
from src.node_storage.state_store import _append_jsonl_line


def test_append_jsonl_line_serializes_parallel_writers(tmp_path):
    path = tmp_path / "runtime_events.jsonl"
    payloads = [
        {"index": index, "text": ("并发内容" + str(index)) * 2000}
        for index in range(40)
    ]

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(lambda payload: _append_jsonl_line(str(path), payload), payloads))

    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert sorted(record["index"] for record in records) == list(range(40))


def test_jsonl_threads_do_not_contend_inside_the_os_file_lock(tmp_path, monkeypatch):
    path = str(tmp_path / "runner.events.jsonl")
    first_has_lock, release, second_started, overlapping_os_call = (Event() for _ in range(4))
    lock = state_store.run_with_interprocess_lock

    def inspect_lock(lock_path, operation):
        if first_has_lock.is_set() and not release.is_set():
            overlapping_os_call.set()

        def protected():
            if not first_has_lock.is_set():
                first_has_lock.set()
                assert release.wait(3)
            return operation()

        return lock(lock_path, protected)

    def second_write():
        second_started.set()
        _append_jsonl_line(path, {"order": 2})

    monkeypatch.setattr(state_store, "run_with_interprocess_lock", inspect_lock)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(_append_jsonl_line, path, {"order": 1})
        assert first_has_lock.wait(3)
        second = executor.submit(second_write)
        try:
            assert second_started.wait(3)
            assert not overlapping_os_call.wait(0.15)
        finally:
            release.set()
        first.result(timeout=3)
        second.result(timeout=3)
    assert not overlapping_os_call.is_set()
