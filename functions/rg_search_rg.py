"""Subprocess ripgrep streaming runner and output parsers for rg_tools."""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time

from functions.rg_search_python import (
    DEFAULT_SKIP_DIRS,
    RG_STOP_WAIT_SEC,
    RG_TIMEOUT_SEC,
    bounded_json_dumps,
    can_append_budgeted,
    narrow_query_suggestions,
    safe_relpath,
)
from src.runtime_cancellation import CancellationRequested, raise_if_cancel_requested

RG_LINE_RE = re.compile(r"^(.*?):(\d+):(.*)$")


def append_rg_globs(cmd: list[str], include_globs: list[str], exclude_globs: list[str]) -> None:
    for pattern in include_globs:
        cmd.extend(["-g", pattern])
    for pattern in exclude_globs:
        cmd.extend(["-g", f"!{pattern}"])
    for directory in sorted(DEFAULT_SKIP_DIRS):
        cmd.extend(["-g", f"!{directory}/**"])


def terminate_process(proc) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=RG_STOP_WAIT_SEC)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=RG_STOP_WAIT_SEC)
        except Exception:
            pass


def run_rg_stream_lines(cmd, on_line, timeout_sec, cancel_source=None, *, cwd=None):
    proc = None
    timed_out = False
    stopped_early = False
    stderr_text = ""
    return_code = None
    had_output = False
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=cwd,
        )
        deadline = time.monotonic() + float(timeout_sec or 0)
        line_queue: queue.Queue[str | None] = queue.Queue()

        def _read_stdout() -> None:
            try:
                if proc.stdout:
                    for raw in proc.stdout:
                        line_queue.put(raw)
            finally:
                line_queue.put(None)

        threading.Thread(target=_read_stdout, daemon=True, name="rg-reader").start()
        while True:
            raise_if_cancel_requested(cancel_source)
            if timeout_sec and time.monotonic() >= deadline:
                from src.tool.tool_tasks import report_tool_progress

                report_tool_progress(
                    {"phase": "scanning", "report_reason": "report_interval_elapsed"},
                    request_report=True,
                )
                timeout_sec = None
            try:
                line = line_queue.get(timeout=0.05)
            except queue.Empty:
                continue
            if line is None:
                break
            had_output = True
            if on_line(line.rstrip("\r\n")):
                stopped_early = True
                break
            if proc.poll() is not None:
                break
    except CancellationRequested:
        stopped_early = True
        raise
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc),
            "timed_out": timed_out,
            "stopped_early": stopped_early,
            "stderr": stderr_text,
            "return_code": return_code,
            "had_output": had_output,
        }
    finally:
        if proc is not None and (timed_out or stopped_early):
            terminate_process(proc)
        if proc is not None:
            try:
                stderr_text = proc.stderr.read() if proc.stderr else ""
            except Exception:
                stderr_text = ""
            try:
                return_code = proc.wait(timeout=RG_STOP_WAIT_SEC)
            except Exception:
                return_code = proc.poll()
    return {
        "ok": True,
        "timed_out": timed_out,
        "stopped_early": stopped_early,
        "stderr": stderr_text,
        "return_code": return_code,
        "had_output": had_output,
    }


def parse_rg_line(raw_line):
    if not isinstance(raw_line, str) or not raw_line:
        return None
    match = RG_LINE_RE.match(raw_line)
    if not match:
        return None
    try:
        line_number = int(match.group(2))
    except Exception:
        return None
    return match.group(1), line_number, match.group(3)


def search_with_rg(
    *,
    rg_path: str,
    root: str,
    query: str,
    include_globs: list[str],
    exclude_globs: list[str],
    case_sensitive: bool,
    fixed_strings: bool,
    limit: int,
    char_limit: int,
    cancel_source=None,
    run_stream_fn=run_rg_stream_lines,
    timeout_sec: float = RG_TIMEOUT_SEC,
) -> str:
    matches: list[dict] = []
    stopped_by_char_limit = False
    cmd = [rg_path, "-n", "--color", "never", "--no-messages", "--max-columns", "400", "--max-columns-preview"]
    if fixed_strings:
        cmd.append("-F")
    if not case_sensitive:
        cmd.append("-i")
    append_rg_globs(cmd, include_globs, exclude_globs)
    cmd.extend([query, "."])

    def _on_line(raw_line):
        nonlocal stopped_by_char_limit
        parsed = parse_rg_line(raw_line)
        if not parsed:
            return False
        file_path, line_number, line_text = parsed
        if not os.path.isabs(file_path):
            file_path = os.path.abspath(os.path.join(root, file_path))
        match = {
            "file_path": file_path,
            "relative_path": safe_relpath(file_path, root),
            "line": line_number,
            "match": str(line_text or "").strip()[:400],
        }
        if not can_append_budgeted(matches, match, char_limit=char_limit):
            stopped_by_char_limit = True
            return True
        matches.append(match)
        return len(matches) >= limit

    meta = run_stream_fn(cmd, _on_line, timeout_sec=timeout_sec, cancel_source=cancel_source, cwd=root)
    if not meta.get("ok"):
        return json.dumps(
            {
                "status": "error",
                "engine": "rg",
                "query": query,
                "project_root": root,
                "error": str(meta.get("error") or "failed to execute rg"),
            },
            ensure_ascii=False,
        )
    return_code = meta.get("return_code")
    if not meta.get("timed_out") and isinstance(return_code, int) and return_code not in (0, 1):
        return json.dumps(
            {
                "status": "error",
                "engine": "rg",
                "query": query,
                "project_root": root,
                "return_code": return_code,
                "stderr": str(meta.get("stderr") or ""),
            },
            ensure_ascii=False,
        )
    truncated = len(matches) >= limit or bool(meta.get("timed_out")) or stopped_by_char_limit
    return bounded_json_dumps(
        {
            "status": "success",
            "engine": "rg",
            "query": query,
            "project_root": root,
            "fixed_strings": fixed_strings,
            "case_sensitive": case_sensitive,
            "matches": matches,
            "matches_returned": len(matches),
            "estimated_or_observed_total_matches": None if truncated else len(matches),
            "truncated": truncated,
            "truncation_reason": (
                "output_char_limit"
                if stopped_by_char_limit
                else "max_results" if len(matches) >= limit else "timeout" if meta.get("timed_out") else ""
            ),
            "output_char_limit": int(char_limit),
            "next_query_suggestions": narrow_query_suggestions() if truncated else [],
            "timed_out": bool(meta.get("timed_out")),
        },
        list_key="matches",
        char_limit=char_limit,
    )


def list_files_with_rg(
    *,
    rg_path: str,
    root: str,
    include_globs: list[str],
    exclude_globs: list[str],
    limit: int,
    char_limit: int,
    cancel_source=None,
    run_stream_fn=run_rg_stream_lines,
    timeout_sec: float = RG_TIMEOUT_SEC,
) -> str:
    matches: list[dict] = []
    scanned_files = 0
    stopped_by_char_limit = False
    cmd = [rg_path, "--files", "--no-messages"]
    append_rg_globs(cmd, include_globs, exclude_globs)
    cmd.append(".")

    def _on_line(raw_line):
        nonlocal scanned_files, stopped_by_char_limit
        file_path = str(raw_line or "").strip()
        if not file_path:
            return False
        scanned_files += 1
        if not os.path.isabs(file_path):
            file_path = os.path.abspath(os.path.join(root, file_path))
        match = {"file_path": file_path, "relative_path": safe_relpath(file_path, root)}
        if not can_append_budgeted(matches, match, char_limit=char_limit):
            stopped_by_char_limit = True
            return True
        matches.append(match)
        return len(matches) >= limit

    meta = run_stream_fn(cmd, _on_line, timeout_sec=timeout_sec, cancel_source=cancel_source, cwd=root)
    if not meta.get("ok"):
        return json.dumps(
            {
                "status": "error",
                "engine": "rg",
                "project_root": root,
                "error": str(meta.get("error") or "failed to execute rg"),
            },
            ensure_ascii=False,
        )
    return_code = meta.get("return_code")
    if not meta.get("timed_out") and isinstance(return_code, int) and return_code not in (0, 1):
        return json.dumps(
            {
                "status": "error",
                "engine": "rg",
                "project_root": root,
                "return_code": return_code,
                "stderr": str(meta.get("stderr") or ""),
            },
            ensure_ascii=False,
        )
    truncated = len(matches) >= limit or bool(meta.get("timed_out")) or stopped_by_char_limit
    return bounded_json_dumps(
        {
            "status": "success",
            "engine": "rg",
            "project_root": root,
            "scanned_files": scanned_files,
            "files": matches,
            "files_returned": len(matches),
            "truncated": truncated,
            "truncation_reason": (
                "output_char_limit"
                if stopped_by_char_limit
                else "max_results" if len(matches) >= limit else "timeout" if meta.get("timed_out") else ""
            ),
            "result_chars_limit": int(char_limit),
            "next_query_suggestions": narrow_query_suggestions() if truncated else [],
            "timed_out": bool(meta.get("timed_out")),
        },
        list_key="files",
        char_limit=char_limit,
    )
