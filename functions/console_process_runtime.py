import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any

from functions.console_output_accumulator import BoundedStreamAccumulator, BoundedStreamSnapshot


@dataclass
class PipeReader:
    thread: threading.Thread
    chunks: Any
    errors: list[BaseException]
    accumulator: BoundedStreamAccumulator | None = None


def terminate_process(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    if os.name == "nt":
        _terminate_windows_process_tree(proc)
        return
    if getattr(proc, "_agentpark_process_group", False):
        _terminate_posix_process_group(proc)
        return
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=0.5)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=0.5)
        except Exception:
            pass


def _terminate_posix_process_group(proc: subprocess.Popen) -> None:
    # Only processes explicitly started in their own session reach this branch.
    # Kill the group even if the shell exited but descendants still hold its pipes.
    if int(getattr(proc, "pid", 0) or 0) <= 0:
        _terminate_process_fallback(proc)
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        pass
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    proc.wait(timeout=0.5)


def start_process_pipe_readers(
    proc: subprocess.Popen,
    *,
    max_bytes_per_stream: int | None = None,
    spill_dir: str | None = None,
) -> tuple[PipeReader | None, PipeReader | None]:
    stdout_reader = (
        _start_pipe_reader(
            proc.stdout,
            name="console-stdout-reader",
            stream_name="stdout",
            max_bytes=max_bytes_per_stream,
            spill_dir=spill_dir,
        )
        if proc.stdout is not None
        else None
    )
    stderr_reader = (
        _start_pipe_reader(
            proc.stderr,
            name="console-stderr-reader",
            stream_name="stderr",
            max_bytes=max_bytes_per_stream,
            spill_dir=spill_dir,
        )
        if proc.stderr is not None
        else None
    )
    return stdout_reader, stderr_reader


def collect_process_output_bounded(
    proc: subprocess.Popen,
    stdout_reader: PipeReader | None,
    stderr_reader: PipeReader | None,
) -> tuple[BoundedStreamSnapshot, BoundedStreamSnapshot]:
    cleaned_process_tree = False

    def cleanup_process_tree_once() -> None:
        nonlocal cleaned_process_tree
        if cleaned_process_tree:
            return
        cleaned_process_tree = True
        terminate_process(proc)

    stdout_snap = _collect_pipe_reader_snapshot(
        stdout_reader, stream_name="stdout", on_timeout=cleanup_process_tree_once,
    )
    stderr_snap = _collect_pipe_reader_snapshot(
        stderr_reader, stream_name="stderr", on_timeout=cleanup_process_tree_once,
    )
    return stdout_snap, stderr_snap


def collect_process_output(
    proc: subprocess.Popen,
    stdout_reader: PipeReader | None,
    stderr_reader: PipeReader | None,
) -> tuple[bytes, bytes]:
    stdout_snap, stderr_snap = collect_process_output_bounded(proc, stdout_reader, stderr_reader)
    return (
        stdout_snap.raw_bytes if not stdout_snap.spilled else stdout_snap.tail_bytes,
        stderr_snap.raw_bytes if not stderr_snap.spilled else stderr_snap.tail_bytes,
    )


def _terminate_windows_process_tree(proc: subprocess.Popen) -> None:
    pid = int(getattr(proc, "pid", 0) or 0)
    if pid <= 0:
        _terminate_process_fallback(proc)
        return

    descendant_pids = _windows_descendant_process_ids(pid)
    for process_id in [pid, *descendant_pids]:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process_id), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        except Exception:
            continue

    try:
        proc.wait(timeout=0.5)
    except Exception:
        _terminate_process_fallback(proc)


def _windows_descendant_process_ids(root_pid: int) -> list[int]:
    script = (
        "$root = [int]$args[0]; "
        "$items = Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId; "
        "$known = @{}; "
        "$known[$root] = $true; "
        "$added = $true; "
        "while ($added) { "
        "  $added = $false; "
        "  foreach ($item in $items) { "
        "    $processId = [int]$item.ProcessId; "
        "    $parent = [int]$item.ParentProcessId; "
        "    if ($known.ContainsKey($parent) -and -not $known.ContainsKey($processId)) { "
        "      $known[$processId] = $true; "
        "      $added = $true; "
        "    } "
        "  } "
        "} "
        "$known.Keys | Where-Object { $_ -ne $root } | Sort-Object"
    )
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script, str(root_pid)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except Exception:
        return []
    if completed.returncode != 0:
        return []
    process_ids: list[int] = []
    for line in str(completed.stdout or "").splitlines():
        try:
            process_id = int(line.strip())
        except ValueError:
            continue
        if process_id > 0 and process_id != root_pid:
            process_ids.append(process_id)
    return process_ids


def _terminate_process_fallback(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=0.5)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=0.5)
        except Exception:
            pass


def _start_pipe_reader(
    pipe,
    *,
    name: str,
    stream_name: str = "stream",
    max_bytes: int | None = None,
    spill_dir: str | None = None,
) -> PipeReader:
    accumulator = (
        BoundedStreamAccumulator(max_bytes=max_bytes, stream_name=stream_name, spill_dir=spill_dir)
        if max_bytes is not None and max_bytes > 0
        else None
    )
    chunks: Any = accumulator if accumulator is not None else []
    errors: list[BaseException] = []

    def _read_pipe() -> None:
        try:
            while True:
                data = pipe.read(8192)
                if not data:
                    break
                chunks.append(data)
        except BaseException as exc:
            errors.append(exc)
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    thread = threading.Thread(target=_read_pipe, daemon=True, name=name)
    thread.start()
    return PipeReader(thread=thread, chunks=chunks, errors=errors, accumulator=accumulator)


def _join_pipe_reader(
    reader: PipeReader,
    *,
    total_timeout: float = 5.0,
    poll_interval: float = 0.05,
) -> bool:
    deadline = time.monotonic() + total_timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        reader.thread.join(timeout=min(remaining, poll_interval))
        if not reader.thread.is_alive():
            return True
    return not reader.thread.is_alive()


def _collect_pipe_reader_snapshot(
    reader: PipeReader | None,
    *,
    stream_name: str,
    on_timeout=None,
) -> BoundedStreamSnapshot:
    if reader is None:
        return BoundedStreamSnapshot(b"", b"", b"", 0, 0, False, None)
    finished = _join_pipe_reader(reader, total_timeout=5.0)
    if not finished and callable(on_timeout):
        on_timeout()
        _join_pipe_reader(reader, total_timeout=1.0)
    if reader.errors:
        if reader.accumulator is not None:
            reader.accumulator.finalize()
        error = reader.errors[0]
        raise RuntimeError(
            f"{stream_name} reader failed: {type(error).__name__}: {error}"
        ) from error
    if reader.accumulator is not None:
        return reader.accumulator.finalize()
    raw = b"".join(reader.chunks)
    return BoundedStreamSnapshot(raw, raw, raw, len(raw), raw.count(b"\n"), False, None)
