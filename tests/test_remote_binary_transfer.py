"""Tests for Track W2-A: no-follow confinement, checked binary streaming, and concurrency limits."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.peer_network.channel import (
    DEFAULT_MAX_CONCURRENT_TASKS, DEFAULT_MAX_PENDING_REQUESTS, MAX_CONCURRENCY_LIMIT, PeerChannel,
)
from src.peer_network.contracts import PeerCall
from src.remote_worker.client import JsonHttpTransport, RemoteWorkerClient
from src.remote_worker.identity import IdentityStore, WorkerConfiguration
from src.remote_workspace.binary_transfer import (
    BinaryFileStreamReceiver, BinaryFileStreamSender, BinaryTransferCancelledError,
    BinaryTransferIntegrityError, CheckedTransferRegistry, FileTooLargeError,
    open_checked_file_download, prepare_checked_file_download,
)
from src.remote_workspace.directories import list_directories
from src.remote_workspace.no_follow import (
    NotRegularFileError, PathEscapeError, SymlinkDisallowedError,
    open_confined_regular_file, resolve_confined_path,
)
from src.remote_workspace.operations import WorkspaceOperationRegistry
from src.remote_workspace.protocol import (
    BINARY_TRANSFER_CHANNEL, BinaryFrameFlags, CAPABILITY_CHECKED_BINARY_FILE_READ,
    HEADER_BYTES, RemoteTask, decode_binary_frame, encode_binary_frame,
    supports_checked_binary_file_read,
)


def _create_symlink(src: Path, dst: Path, *, target_is_directory: bool = False) -> None:
    try:
        os.symlink(src, dst, target_is_directory=target_is_directory)
    except OSError as exc:
        pytest.skip(f"OS does not permit symlink creation in test environment: {exc}")


def test_resolve_confined_path_allows_regular_files_and_blocks_escapes(tmp_path: Path):
    ws, sibling = tmp_path / "workspace", tmp_path / "workspace_evil"
    ws.mkdir(); sibling.mkdir()
    (sibling / "secret.txt").write_text("nope", encoding="utf-8")
    nested = ws / "sub" / "data.bin"
    nested.parent.mkdir(); nested.write_bytes(b"hello")

    info = resolve_confined_path(ws, "sub/data.bin")
    assert info.exists and info.is_file and not info.followed_symlink
    assert info.relative_path == "sub/data.bin" and info.resolved_path == nested.resolve()
    assert resolve_confined_path(ws, str(nested)).resolved_path == nested.resolve()
    for escaped in ("../workspace_evil/secret.txt", str(sibling / "secret.txt"), "sub/../../outside.txt", "sub/data.bin\x00.txt"):
        with pytest.raises(PathEscapeError):
            resolve_confined_path(ws, escaped)


def test_resolve_confined_path_blocks_file_and_intermediate_symlinks(tmp_path: Path):
    ws, outside = tmp_path / "ws", tmp_path / "outside"
    ws.mkdir(); outside.mkdir()
    real_inside, real_outside = ws / "real.txt", outside / "secret.txt"
    real_inside.write_text("inside", encoding="utf-8"); real_outside.write_text("secret", encoding="utf-8")
    real_dir = ws / "real_dir"
    real_dir.mkdir(); (real_dir / "nested.txt").write_text("nested", encoding="utf-8")
    _create_symlink(real_inside, ws / "link_inside.txt")
    _create_symlink(real_outside, ws / "link_outside.txt")
    _create_symlink(real_dir, ws / "link_dir", target_is_directory=True)
    _create_symlink(outside, ws / "link_outside_dir", target_is_directory=True)

    for rel in ("link_inside.txt", "link_dir/nested.txt", "link_dir/../real.txt"):
        with pytest.raises(SymlinkDisallowedError):
            resolve_confined_path(ws, rel, follow_symlinks=False)
    allowed = resolve_confined_path(ws, "link_inside.txt", follow_symlinks=True)
    assert allowed.resolved_path == real_inside.resolve() and allowed.followed_symlink is True
    for rel in ("link_outside.txt", "link_outside_dir/secret.txt"):
        with pytest.raises(PathEscapeError):
            resolve_confined_path(ws, rel, follow_symlinks=True)


def test_open_confined_regular_file_detects_toctou_inode_swap_and_directories(tmp_path: Path, monkeypatch):
    ws = tmp_path / "ws"
    (ws / "subdir").mkdir(parents=True); (ws / "file.bin").write_bytes(b"payload")
    with pytest.raises(NotRegularFileError):
        open_confined_regular_file(ws, "subdir")

    real_fstat = os.fstat
    def swapped_fstat(fd: int):
        st = real_fstat(fd)
        return SimpleNamespace(st_mode=st.st_mode, st_dev=st.st_dev, st_ino=st.st_ino + 999999, st_size=st.st_size, st_mtime_ns=st.st_mtime_ns)
    monkeypatch.setattr(os, "fstat", swapped_fstat)
    with pytest.raises(SymlinkDisallowedError, match="TOCTOU"):
        open_confined_regular_file(ws, "file.bin")


def test_directories_and_operations_enforce_no_follow_by_default(tmp_path: Path):
    ws, outside = tmp_path / "ws", tmp_path / "outside"
    (ws / "real_dir").mkdir(parents=True)
    outside.mkdir()
    (ws / "hello.txt").write_text("ok", encoding="utf-8")
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    _create_symlink(outside, ws / "linked_dir", target_is_directory=True)
    _create_symlink(ws / "hello.txt", ws / "linked_file.txt")
    _create_symlink(outside / "secret.txt", ws / "linked_img.png")

    assert [e["name"] for e in json.loads(list_directories({}, str(ws)))["files"]] == ["real_dir"]
    with pytest.raises(SymlinkDisallowedError):
        list_directories({"path": str(ws / "linked_dir")}, str(ws))
    listing_follow = json.loads(list_directories({"follow_symlinks": True}, str(ws)))
    assert sorted(e["name"] for e in listing_follow["files"]) == ["linked_dir", "real_dir"]

    ops = WorkspaceOperationRegistry()
    assert CAPABILITY_CHECKED_BINARY_FILE_READ in ops.protocol_capabilities
    assert supports_checked_binary_file_read(ops.advertised_capabilities)

    with pytest.raises(SymlinkDisallowedError):
        ops.execute(RemoteTask("t1", "read_file", {"file_path": "linked_file.txt"}, str(ws), 5.0))
    with pytest.raises(PathEscapeError):
        ops.execute(RemoteTask("t2", "read_file", {"file_path": "../outside/secret.txt"}, str(ws), 5.0))
    with pytest.raises(SymlinkDisallowedError):
        ops.execute(RemoteTask("t3", "view_image", {"path": "linked_img.png"}, str(ws), 5.0))

    prepared = json.loads(ops.execute(RemoteTask("t4", "checked_read_binary_file", {"path": "hello.txt"}, str(ws), 5.0)))
    assert prepared["status"] == "prepared" and prepared["capability"] == CAPABILITY_CHECKED_BINARY_FILE_READ
    assert prepared["metadata"]["relative_path"] == "hello.txt" and prepared["metadata"]["size_bytes"] == 2
    assert prepared["metadata"]["sha256_preview_or_none"] is None and "content" not in prepared

    cancelled = json.loads(ops.execute(RemoteTask(
        "t5", "download_file_stream", {"phase": "cancel", "transfer_id": prepared["metadata"]["transfer_id"]}, str(ws), 5.0,
    )))
    assert cancelled["status"] == "cancelled" and cancelled["closed"] is True


def test_phase1_metadata_and_authorization_denial_sends_zero_bytes(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "payload.bin").write_bytes(b"\x00\x01\x02\xff" * 1024)

    meta = prepare_checked_file_download(ws, "payload.bin", max_bytes=10_000)
    assert meta.size_bytes == 4096 and meta.sha256_preview_or_none is None
    assert meta.relative_path == "payload.bin" and meta.follow_symlinks is False
    assert BINARY_TRANSFER_CHANNEL == "agentpark.file.v1"

    with pytest.raises(FileTooLargeError):
        prepare_checked_file_download(ws, "payload.bin", max_bytes=100)

    sent_frames: list[bytes] = []
    ops = WorkspaceOperationRegistry()

    async def scenario():
        with pytest.raises(PermissionError, match="rejected"):
            await ops.download_file_stream(str(ws), "payload.bin", sent_frames.append, authorize=lambda _m: False)

    asyncio.run(scenario())
    assert sent_frames == []


def test_streaming_binary_transfer_sliding_window_and_sha256(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    raw_bytes = bytes((i * 31 + 7) % 256 for i in range(65536)) * 32  # 2 MiB across 32 x 64 KiB chunks
    (ws / "large.bin").write_bytes(raw_bytes)
    expected_sha = hashlib.sha256(raw_bytes).hexdigest()
    dest = tmp_path / "downloaded.bin"
    observed_max_inflight, data_frame_sizes = 0, []

    async def run_transfer(name: str, expected_size: int, chunk_bytes: int, window_chunks: int):
        nonlocal observed_max_inflight
        registry = CheckedTransferRegistry()
        meta = prepare_checked_file_download(ws, name, session_registry=registry)
        assert meta.size_bytes == expected_size
        handle = registry.consume(meta.transfer_id)
        sender_ref: list[BinaryFileStreamSender] = []
        receiver_ref: list[BinaryFileStreamReceiver] = []
        inflight = 0

        async def s_to_r(frame: bytes) -> None:
            nonlocal inflight, observed_max_inflight
            hdr, payload = decode_binary_frame(frame)
            if hdr.flags == BinaryFrameFlags.DATA:
                data_frame_sizes.append(len(frame))
                assert len(frame) == HEADER_BYTES + len(payload)
                inflight += 1
                observed_max_inflight = max(observed_max_inflight, inflight)
            receiver_ref[0].on_frame(frame)

        async def r_to_s(frame: bytes) -> None:
            nonlocal inflight
            hdr, _ = decode_binary_frame(frame)
            if hdr.flags == BinaryFrameFlags.ACK and hdr.seq != 0xFFFFFFFF:
                inflight -= 1
            sender_ref[0].on_frame(frame)

        with open(dest, "wb") as sink:
            sender = BinaryFileStreamSender(meta, handle.stream, s_to_r, chunk_bytes=chunk_bytes, window_chunks=window_chunks)
            receiver = BinaryFileStreamReceiver(meta, sink, r_to_s, chunk_bytes=chunk_bytes, window_chunks=window_chunks)
            sender_ref.append(sender)
            receiver_ref.append(receiver)
            return await asyncio.gather(sender.send_all(), receiver.receive_all())

    send_s, recv_s = asyncio.run(run_transfer("large.bin", len(raw_bytes), 65536, 4))
    assert send_s.sha256 == recv_s.sha256 == expected_sha
    assert recv_s.bytes_transferred == len(raw_bytes) and recv_s.chunks_transferred == 32
    assert observed_max_inflight <= 4 and data_frame_sizes == [HEADER_BYTES + 65536] * 32
    assert dest.read_bytes() == raw_bytes

    (ws / "empty.bin").write_bytes(b"")
    send_e, recv_e = asyncio.run(run_transfer("empty.bin", 0, 65536, 4))
    assert send_e.bytes_transferred == recv_e.bytes_transferred == 0
    assert send_e.sha256 == recv_e.sha256 == hashlib.sha256(b"").hexdigest()


def test_binary_transfer_detects_corruption_and_supports_cancellation(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "check.bin").write_bytes(b"A" * 200_000)

    async def corrupt_scenario():
        with open_checked_file_download(ws, "check.bin") as handle:
            sink, sender_ref, receiver_ref = io.BytesIO(), [], []

            async def corrupt_forward(frame: bytes) -> None:
                hdr, payload = decode_binary_frame(frame)
                if hdr.flags == BinaryFrameFlags.DATA and hdr.seq == 1:
                    frame = encode_binary_frame(hdr, b"B" + payload[1:])
                receiver_ref[0].on_frame(frame)

            sender = BinaryFileStreamSender(handle.metadata, handle.stream, corrupt_forward, chunk_bytes=32768, window_chunks=4, close_stream=False)
            receiver = BinaryFileStreamReceiver(handle.metadata, sink, lambda f: sender_ref[0].on_frame(f), chunk_bytes=32768, window_chunks=4)
            sender_ref.append(sender)
            receiver_ref.append(receiver)
            results = await asyncio.gather(sender.send_all(), receiver.receive_all(), return_exceptions=True)
            assert isinstance(results[1], BinaryTransferIntegrityError) and isinstance(results[0], Exception)

    async def cancel_scenario():
        with open_checked_file_download(ws, "check.bin") as handle:
            sink, cancel, sender_ref, receiver_ref = io.BytesIO(), asyncio.Event(), [], []

            async def forward_and_cancel(frame: bytes) -> None:
                hdr, _ = decode_binary_frame(frame)
                if hdr.flags == BinaryFrameFlags.DATA and hdr.seq == 1:
                    cancel.set()
                receiver_ref[0].on_frame(frame)

            sender = BinaryFileStreamSender(handle.metadata, handle.stream, forward_and_cancel, chunk_bytes=32768, window_chunks=2, close_stream=False)
            receiver = BinaryFileStreamReceiver(handle.metadata, sink, lambda f: sender_ref[0].on_frame(f), chunk_bytes=32768, window_chunks=2)
            sender_ref.append(sender)
            receiver_ref.append(receiver)
            results = await asyncio.gather(
                sender.send_all(cancel_event=cancel), receiver.receive_all(cancel_event=cancel), return_exceptions=True,
            )
            assert any(isinstance(r, BinaryTransferCancelledError) for r in results)

    asyncio.run(corrupt_scenario())
    asyncio.run(cancel_scenario())


class _LoopbackDataChannel:
    def __init__(self) -> None:
        self.readyState, self.bufferedAmount, self.peer = "open", 0, None
        self._handlers: dict[str, list] = {}

    def on(self, event: str, callback) -> None:
        self._handlers.setdefault(event, []).append(callback)

    def send(self, data: bytes) -> None:
        assert self.peer is not None
        for cb in self.peer._handlers.get("message", ()):
            cb(data)

    def close(self) -> None:
        self.readyState = "closed"
        for cb in self._handlers.get("close", ()):
            cb()


def test_peer_channel_configurable_concurrency_and_backpressure():
    async def scenario():
        ch_a, ch_b = _LoopbackDataChannel(), _LoopbackDataChannel()
        ch_a.peer, ch_b.peer = ch_b, ch_a
        gate, entered = asyncio.Event(), 0

        async def dispatch(call: PeerCall) -> dict:
            nonlocal entered
            entered += 1
            if entered >= 20:
                gate.set()
            await gate.wait()
            return {"text": call.text}

        a, b = PeerChannel(ch_a, dispatch), PeerChannel(ch_b, dispatch)
        assert a.max_concurrent_tasks == DEFAULT_MAX_CONCURRENT_TASKS == 64
        assert a.max_pending_requests == DEFAULT_MAX_PENDING_REQUESTS == 64

        calls = [
            a.call(PeerCall(operation="agent_message", text=f"m{i}", message_id=f"id{i}",
                            graph_id="g", node_id="n", source_graph_id="g", source_node_id="n"))
            for i in range(20)
        ]
        assert [r["text"] for r in await asyncio.gather(*calls)] == [f"m{i}" for i in range(20)]

        ch_c = _LoopbackDataChannel()
        c = PeerChannel(ch_c, dispatch, max_concurrent_tasks=MAX_CONCURRENCY_LIMIT, max_pending_requests=2)
        assert c.max_concurrent_tasks == 256 and c.max_pending_requests == 2
        with pytest.raises(ValueError):
            PeerChannel(ch_c, dispatch, max_concurrent_tasks=0)
        with pytest.raises(ValueError):
            PeerChannel(ch_c, dispatch, max_pending_requests=MAX_CONCURRENCY_LIMIT + 1)

        ch_a.bufferedAmount = 300_000
        async def drain():
            await asyncio.sleep(0.03)
            ch_a.bufferedAmount = 0
        drain_task = asyncio.create_task(drain())
        assert await a.call(PeerCall(operation="graphs")) == {"text": ""}
        await drain_task

    asyncio.run(scenario())


def test_remote_worker_client_bounded_concurrent_polling(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    store = IdentityStore(tmp_path / "state" / "identity.json")
    config = WorkerConfiguration(store, store.load_or_create())
    config.configure_server("http://agentpark.example:8766")

    ops = WorkspaceOperationRegistry()
    barrier = threading.Barrier(3, timeout=3.0)
    active_lock, active_now, max_parallel = threading.Lock(), 0, 0

    def slow_read(*, agent, file_path, **kwargs):
        nonlocal active_now, max_parallel
        with active_lock:
            active_now += 1
            max_parallel = max(max_parallel, active_now)
        try:
            barrier.wait()
            return json.dumps({"status": "success", "file_path": file_path})
        finally:
            with active_lock:
                active_now -= 1

    ops._operations["read_file"] = slow_read
    for idx in range(3):
        (ws / f"f{idx}.txt").write_text("x", encoding="utf-8")

    class ConcurrentTransport(JsonHttpTransport):
        def __init__(self) -> None:
            self.lock = threading.Lock()
            self.tasks, self.submitted, self.registered_caps = [f"task-{i}" for i in range(3)], [], []
            self.client: RemoteWorkerClient | None = None

        def post(self, url, payload, *, timeout):
            if url.endswith("/register"):
                self.registered_caps = list(payload["capabilities"])
                return {"ok": True, "worker_id": "w1", "token": "tok", "protocol_version": 2}
            if url.endswith("/cancellations/poll"):
                time.sleep(0.05)
                return {"ok": True, "task_ids": []}
            if url.endswith("/poll"):
                with self.lock:
                    if not self.tasks:
                        time.sleep(0.05)
                        return {"ok": True, "task": None}
                    tid = self.tasks.pop(0)
                idx = tid.split("-")[1]
                return {"ok": True, "task": {"task_id": tid, "tool_name": "read_file",
                                             "arguments": {"file_path": f"f{idx}.txt"}, "working_path": str(ws), "timeout_seconds": 5}}
            if url.endswith("/result"):
                with self.lock:
                    self.submitted.append(url.split("/tasks/")[1].split("/")[0])
                    if len(self.submitted) >= 3 and self.client is not None:
                        self.client.stop()
                return {"ok": True}
            raise AssertionError(f"Unexpected URL: {url}")

    transport = ConcurrentTransport()
    client = RemoteWorkerClient(
        config, ops, workspace_path=str(ws), display_name="Worker",
        transport=transport, retry_delay_seconds=0.01, max_concurrent_tasks=3,
    )
    transport.client = client
    worker_thread = threading.Thread(target=client.run_forever)
    worker_thread.start()
    worker_thread.join(timeout=6.0)

    assert not worker_thread.is_alive() and max_parallel == 3
    assert sorted(transport.submitted) == ["task-0", "task-1", "task-2"]
    assert CAPABILITY_CHECKED_BINARY_FILE_READ in transport.registered_caps
