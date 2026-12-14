import json
from pathlib import Path

import pytest

from src.file_transaction import atomic_write_text
from src.node_storage import node_memory_archive, node_memory_archive_index
def record(record_id, day="2026-01-02"):
    return {"id": record_id, "role": "user", "created_at": f"{day} 12:00:00",
            "parts": [{"type": "text", "text": record_id}]}


def test_archive_reuses_index_and_deduplicates_within_and_across_batches(tmp_path, monkeypatch):
    index = node_memory_archive_index.ArchiveIdIndex()
    monkeypatch.setattr(node_memory_archive, "_ARCHIVE_IDS", index)
    calls = []
    append_text = node_memory_archive.append_text

    def counted_append(path, text):
        calls.append(Path(path).name)
        append_text(path, text)

    monkeypatch.setattr(node_memory_archive, "append_text", counted_append)
    failures = []
    first, second, third = map(record, ("one", "two", "three"))
    node_memory_archive.archive_records(str(tmp_path), [first, second, first], failures)
    assert not failures

    def unexpected_parse(path):
        pytest.fail(f"Warm archive was re-read: {path}")

    monkeypatch.setattr(node_memory_archive_index, "read_record_ids", unexpected_parse)
    node_memory_archive.archive_records(str(tmp_path), [second, third], failures)
    assert not failures
    base = tmp_path / "archive" / "2026-01-02"
    rows = (base / "messages.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(row)["id"] for row in rows] == ["one", "two", "three"]
    assert (base / "memory.md").read_text(encoding="utf-8").count("<!-- message_id:") == 3
    assert calls == ["messages.jsonl", "memory.md"] * 2


def test_archive_index_invalidates_on_same_size_replacement_and_reports_corruption(tmp_path):
    path = str(tmp_path / "messages.jsonl")
    index = node_memory_archive_index.ArchiveIdIndex()
    atomic_write_text(path, json.dumps(record("before")) + "\n")
    assert index.read(path) == {"before"}
    atomic_write_text(path, json.dumps(record("after!")) + "\n")
    assert index.read(path) == {"after!"}
    atomic_write_text(path, "invalid JSONL\n")
    with pytest.raises(ValueError, match="invalid JSONL record at line 1"):
        index.read(path)
