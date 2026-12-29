"""Tests for cross-platform private directory and file permission hardening (Item #19)."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import pytest

from src.long_term_memory.store import MemoryStore
from src.node_storage import node_memory_conversation, rotating_event_log, secure_fs
from src.node_storage.node_memory_records import build_node_memory_record
from src.workspace_git.turn_checkpoint import TurnCheckpointRecord, TurnFileCheckpointService


def test_ensure_private_dir_posix_only_hardens_newly_created_dirs(tmp_path, monkeypatch):
    existing_root = tmp_path / "existing_root"
    existing_root.mkdir()
    target = existing_root / "nested" / "leaf"

    mkdir_calls: list[tuple[Path, int]] = []
    chmod_calls: list[tuple[Path, int]] = []
    real_mkdir = os.mkdir

    def fake_mkdir(path, mode=0o777):
        mkdir_calls.append((Path(path), mode))
        real_mkdir(path)

    def fake_chmod(path, mode):
        chmod_calls.append((Path(path), mode))

    monkeypatch.setattr(secure_fs, "_is_posix", lambda: True)
    monkeypatch.setattr(secure_fs.os, "mkdir", fake_mkdir)
    monkeypatch.setattr(secure_fs.os, "chmod", fake_chmod)

    result = secure_fs.ensure_private_dir(target)
    assert result == target and target.is_dir()
    assert mkdir_calls == [
        (existing_root / "nested", 0o700),
        (existing_root / "nested" / "leaf", 0o700),
    ]
    assert chmod_calls == [
        (existing_root / "nested", 0o700),
        (existing_root / "nested" / "leaf", 0o700),
    ]

    # Calling again on existing directory must NOT touch permissions.
    chmod_calls.clear()
    mkdir_calls.clear()
    assert secure_fs.ensure_private_dir(target) == target
    assert mkdir_calls == [] and chmod_calls == []

    # Existing regular file at target raises FileExistsError.
    regular_file = tmp_path / "not_a_dir"
    regular_file.write_text("x", encoding="utf-8")
    with pytest.raises(FileExistsError):
        secure_fs.ensure_private_dir(regular_file)


def test_open_private_file_posix_uses_0600_opener_and_preserves_existing(tmp_path, monkeypatch):
    open_calls: list[tuple[str, int, int]] = []
    chmod_calls: list[tuple[str, int]] = []
    real_os_open = os.open

    def fake_os_open(path, flags, mode=0o777):
        open_calls.append((str(path), flags, mode))
        return real_os_open(path, flags, mode)

    monkeypatch.setattr(secure_fs, "_is_posix", lambda: True)
    monkeypatch.setattr(secure_fs.os, "open", fake_os_open)
    monkeypatch.setattr(secure_fs.os, "chmod", lambda p, m: chmod_calls.append((str(p), m)))

    txt_path = tmp_path / "events.jsonl"
    with secure_fs.open_private_file(txt_path, "a", encoding="utf-8") as handle:
        handle.write('{"msg":"你好"}\n')
    assert txt_path.read_text(encoding="utf-8") == '{"msg":"你好"}\n'

    bin_path = tmp_path / "events.bin"
    with secure_fs.open_private_file(bin_path, "ab") as handle:
        handle.write(b"raw-bytes\n")
    assert bin_path.read_bytes() == b"raw-bytes\n"

    assert [mode for _, _, mode in open_calls] == [0o600, 0o600]
    assert chmod_calls == []


def test_harden_new_file_posix_and_windows_behavior(tmp_path, monkeypatch):
    f = tmp_path / "db.sqlite3"
    f.write_bytes(b"sqlite")

    chmod_calls: list[tuple[Path, int]] = []
    monkeypatch.setattr(secure_fs.os, "chmod", lambda p, m: chmod_calls.append((Path(p), m)))

    # Windows: no-op
    monkeypatch.setattr(secure_fs, "_is_posix", lambda: False)
    secure_fs.harden_new_file(f)
    assert chmod_calls == []

    # POSIX regular file: chmod 0o600
    monkeypatch.setattr(secure_fs, "_is_posix", lambda: True)
    secure_fs.harden_new_file(f)
    assert chmod_calls == [(f, 0o600)]

    # POSIX symlink: skipped
    chmod_calls.clear()
    monkeypatch.setattr(secure_fs.os.path, "islink", lambda p: True)
    secure_fs.harden_new_file(f)
    assert chmod_calls == []


def test_native_os_secure_fs_roundtrip(tmp_path):
    private_dir = secure_fs.ensure_private_dir(tmp_path / "priv" / "sub")
    assert private_dir.is_dir()
    private_file = private_dir / "data.jsonl"
    with secure_fs.open_private_file(private_file, "a", encoding="utf-8") as handle:
        handle.write("line-1\n")
    secure_fs.harden_new_file(private_file)
    assert private_file.read_text(encoding="utf-8") == "line-1\n"
    if os.name != "nt":
        assert stat.S_IMODE(private_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(private_file.stat().st_mode) == 0o600


def test_rotating_event_log_wires_secure_fs(tmp_path, monkeypatch):
    dir_calls: list[Path] = []
    open_calls: list[tuple[Path, str]] = []
    harden_calls: list[Path] = []

    real_ensure = secure_fs.ensure_private_dir
    real_open = secure_fs.open_private_file

    def track_dir(p):
        dir_calls.append(Path(p))
        return real_ensure(p)

    def track_open(p, mode="a", encoding="utf-8", **kwargs):
        open_calls.append((Path(p), mode))
        return real_open(p, mode, encoding=encoding, **kwargs)

    monkeypatch.setattr(rotating_event_log, "ensure_private_dir", track_dir)
    monkeypatch.setattr(rotating_event_log, "open_private_file", track_open)
    monkeypatch.setattr(rotating_event_log, "harden_new_file", lambda p: harden_calls.append(Path(p)))
    monkeypatch.setattr(rotating_event_log._native_jsonl, "append_jsonl_batch_rotating", None)

    log_path = tmp_path / "logs" / "graph_events.jsonl"
    rotating_event_log._write_batch_unlocked(str(log_path), b'{"ok":true}\n', max_bytes=1024, backup_count=2)
    assert log_path.parent in dir_calls
    assert (log_path, "ab") in open_calls
    assert log_path.read_bytes() == b'{"ok":true}\n'

    # Native path hardens newly created file
    native_log = tmp_path / "native_logs" / "events.jsonl"

    def fake_native(path, data, max_bytes, backup_count):
        Path(path).write_bytes(data)
        return False

    monkeypatch.setattr(rotating_event_log._native_jsonl, "append_jsonl_batch_rotating", fake_native)
    rotating_event_log._write_batch_unlocked(str(native_log), b'{"n":1}\n', max_bytes=1024, backup_count=2)
    assert native_log in harden_calls


def test_long_term_memory_store_hardens_only_newly_created_db(tmp_path, monkeypatch):
    dir_calls: list[Path] = []
    harden_calls: list[Path] = []
    real_ensure = secure_fs.ensure_private_dir

    monkeypatch.setattr("src.long_term_memory.store.ensure_private_dir", lambda p: (dir_calls.append(Path(p)), real_ensure(p))[1])
    monkeypatch.setattr("src.long_term_memory.store.harden_new_file", lambda p: harden_calls.append(Path(p)))

    node_dir = tmp_path / "node_a"
    store1 = MemoryStore(node_dir, "g1", "n1")
    assert store1.root in dir_calls
    assert store1.path in harden_calls

    harden_calls.clear()
    MemoryStore(node_dir, "g1", "n1")
    assert harden_calls == []


def test_node_memory_conversation_and_turn_checkpoint_use_secure_fs(tmp_path, monkeypatch):
    # 1. node_memory_conversation reads via open_private_file
    conv_dir = tmp_path / "conv"
    conv_dir.mkdir()
    mem_path = conv_dir / "memory.md"
    msg_path = conv_dir / "messages.jsonl"
    rec = build_node_memory_record("user", {"id": "m1", "role": "user", "parts": [{"type": "text", "text": "hello"}]})
    import json
    msg_path.write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")

    read_calls: list[Path] = []
    real_open = secure_fs.open_private_file
    monkeypatch.setattr(node_memory_conversation._native_jsonl, "is_available", lambda: False)
    monkeypatch.setattr(
        node_memory_conversation,
        "open_private_file",
        lambda p, mode="r", encoding="utf-8", **kw: (read_calls.append(Path(p)), real_open(p, mode, encoding=encoding, **kw))[1],
    )
    node_memory_conversation._file_index.cache_clear()
    convo = node_memory_conversation.read_conversation(str(mem_path), str(msg_path), running=False)
    assert len(convo) == 1 and convo[0]["id"] == "m1"
    assert msg_path in read_calls

    # 2. TurnFileCheckpointService writes index via ensure_private_dir + open_private_file
    cp_dir = tmp_path / "cp_node"
    cp_opened: list[tuple[Path, str]] = []
    monkeypatch.setattr(
        "src.workspace_git.turn_checkpoint.open_private_file",
        lambda p, mode="a", encoding="utf-8", **kw: (cp_opened.append((Path(p), mode)), real_open(p, mode, encoding=encoding, **kw))[1],
    )
    svc = TurnFileCheckpointService(cp_dir)
    dummy = TurnCheckpointRecord(
        checkpoint_id="chk_abc123", trace_id="tr1", session_id="s1",
        worktree=str(tmp_path), storage_root=str(cp_dir / "shadow_snapshots"),
        before_tree="a" * 40, after_tree="b" * 40,
        before_snapshot_id="s_before", after_snapshot_id="s_after",
        changed_paths=("x.txt",), created_at=1.0,
    )
    svc._append_record(dummy)
    assert (svc.index_path, "a") in cp_opened
    assert svc.get_checkpoint("chk_abc123") == dummy
