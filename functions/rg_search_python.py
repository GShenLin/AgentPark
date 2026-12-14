"""Glob guards, output budget helpers, and Python fallback traversal for rg_tools."""
from __future__ import annotations

import fnmatch
import json
import os
import re
import time

from src.runtime_cancellation import raise_if_cancel_requested

RG_TIMEOUT_SEC = 25
RG_TOOL_TIMEOUT_SEC = 30
RG_STOP_WAIT_SEC = 0.5
RG_SEARCH_OUTPUT_CHAR_LIMIT = 20000
RG_LIST_FILES_OUTPUT_CHAR_LIMIT = 20000
RG_JSON_BUDGET_OVERHEAD = 1200

DEFAULT_SKIP_DIRS = {
    ".git",
    ".svn",
    ".hg",
    ".vs",
    ".idea",
    ".vscode",
    ".pytest_cache",
    ".mypy_cache",
    ".tox",
    "__pycache__",
    "node_modules",
    "venv",
    ".venv",
    "build",
    "dist",
    "out",
    "coverage",
    "Binaries",
    "Intermediate",
    "DerivedDataCache",
    "site-packages",
    "Lib",
}


def resolve_limit(raw_value, default_value: int, hard_max: int) -> int:
    try:
        value = int(raw_value)
    except Exception:
        value = default_value
    return max(1, min(value, hard_max))


def normalize_globs(raw_globs) -> list[str]:
    if not isinstance(raw_globs, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_globs:
        value = str(item or "").strip()
        if not value or value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def normalize_rel_path(path) -> str:
    return str(path or "").replace("\\", "/")


def safe_relpath(path: str, root: str) -> str:
    try:
        return os.path.relpath(path, root)
    except Exception:
        return path


def canonical_glob(pattern) -> str:
    text = normalize_rel_path(str(pattern or "").strip())
    while text.startswith("./"):
        text = text[2:]
    return text.rstrip("/")


def is_broad_glob(pattern) -> bool:
    return canonical_glob(pattern) in {"*", "**", "*.*", "**/*", "**/**", "**/*.*", "."}


def is_broad_glob_set(globs) -> bool:
    return True if not globs else all(is_broad_glob(pattern) for pattern in globs)


def is_unreal_project_root(root: str) -> bool:
    try:
        entries = os.listdir(root)
    except Exception:
        return False
    if any(str(name).lower().endswith(".uproject") for name in entries):
        return True
    return os.path.isdir(os.path.join(root, "Content")) and os.path.isdir(os.path.join(root, "Source"))


def is_broad_unreal_content_glob(pattern) -> bool:
    return canonical_glob(pattern).lower() in {"content", "content/*", "content/**", "content/**/*", "content/**/**"}


def narrow_query_suggestions() -> list[str]:
    return [
        "Source/**/*.cpp",
        "Source/**/*.h",
        "Config/**",
        "*Target.cs",
        "*Build.cs",
        "src/**/*.py",
        "tests/**/*.py",
    ]


def build_list_files_broad_scan_block(*, root: str, include_globs: list[str], max_results: int):
    reason = ""
    if is_broad_glob_set(include_globs):
        reason = "rg_list_files requires a narrow include_globs pattern; whole-project inventory scans are blocked."
    elif is_unreal_project_root(root) and any(is_broad_unreal_content_glob(pattern) for pattern in include_globs):
        reason = "Unreal Content/** inventory scans are blocked because they can produce very large asset lists."
    elif int(max_results or 0) > 5000 and any(is_broad_glob(pattern) for pattern in include_globs):
        reason = "High-limit broad file listing is blocked."
    if not reason:
        return None
    return {
        "status": "blocked",
        "retryable": False,
        "policy": "rg_list_files_broad_scan_guard",
        "reason": reason,
        "project_root": root,
        "include_globs": include_globs,
        "max_results": int(max_results or 0),
        "next_query_suggestions": narrow_query_suggestions(),
    }


def match_any_glob(rel_path: str, globs: list[str]) -> bool:
    if not globs:
        return False
    rel_norm = normalize_rel_path(rel_path)
    base = os.path.basename(rel_norm)
    return any(fnmatch.fnmatch(rel_norm, pattern) or fnmatch.fnmatch(base, pattern) for pattern in globs)


def path_allowed(rel_path: str, include_globs: list[str], exclude_globs: list[str]) -> bool:
    if include_globs and not match_any_glob(rel_path, include_globs):
        return False
    if exclude_globs and match_any_glob(rel_path, exclude_globs):
        return False
    return True


def json_item_chars(item) -> int:
    return len(json.dumps(item, ensure_ascii=False, sort_keys=True))


def can_append_budgeted(items, item, *, char_limit: int, overhead: int = RG_JSON_BUDGET_OVERHEAD) -> bool:
    used = overhead + sum(json_item_chars(existing) + 1 for existing in items)
    return used + json_item_chars(item) + 1 <= int(char_limit)


def bounded_json_dumps(payload: dict, *, list_key: str, char_limit: int) -> str:
    output = dict(payload)
    items = list(output.get(list_key) or [])
    truncated = bool(output.get("truncated"))
    while True:
        output[list_key] = items
        output["truncated"] = truncated
        text = json.dumps(output, ensure_ascii=False)
        if len(text) <= int(char_limit) or not items:
            output["result_chars"] = len(text)
            return json.dumps(output, ensure_ascii=False)
        items.pop()
        truncated = True


def iter_files_fallback(root: str):
    skip_dirs = {name.lower() for name in DEFAULT_SKIP_DIRS}
    for current_root, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d.lower() not in skip_dirs]
        for filename in files:
            yield os.path.join(current_root, filename)


def deadline_expired(deadline: float) -> bool:
    # Scan budgets are status checkpoints, never termination conditions.
    from src.tool.tool_tasks import report_tool_progress

    if time.monotonic() >= deadline:
        report_tool_progress({"phase": "scanning", "report_reason": "report_interval_elapsed"}, request_report=True)
    return False


def _python_search_success(
    *,
    root: str,
    query: str,
    fixed_strings: bool,
    case_sensitive: bool,
    searched_files: int,
    matches: list[dict],
    truncated: bool,
    truncation_reason: str,
    char_limit: int,
    total_matches: int | None,
    timed_out: bool = False,
) -> str:
    return bounded_json_dumps(
        {
            "status": "success",
            "engine": "python",
            "query": query,
            "project_root": root,
            "fixed_strings": fixed_strings,
            "case_sensitive": case_sensitive,
            "searched_files": searched_files,
            "matches": matches,
            "matches_returned": len(matches),
            "estimated_or_observed_total_matches": total_matches,
            "truncated": truncated,
            "truncation_reason": truncation_reason,
            "timed_out": bool(timed_out),
            "output_char_limit": int(char_limit),
            "next_query_suggestions": narrow_query_suggestions() if truncated else [],
        },
        list_key="matches",
        char_limit=char_limit,
    )


def _python_list_success(
    *,
    root: str,
    scanned_files: int,
    matches: list[dict],
    truncated: bool,
    truncation_reason: str,
    char_limit: int,
    timed_out: bool = False,
) -> str:
    return bounded_json_dumps(
        {
            "status": "success",
            "engine": "python",
            "project_root": root,
            "scanned_files": scanned_files,
            "files": matches,
            "files_returned": len(matches),
            "truncated": truncated,
            "truncation_reason": truncation_reason,
            "timed_out": bool(timed_out),
            "result_chars_limit": int(char_limit),
            "next_query_suggestions": narrow_query_suggestions() if truncated else [],
        },
        list_key="files",
        char_limit=char_limit,
    )


def search_with_python(
    *,
    root: str,
    query: str,
    include_globs: list[str],
    exclude_globs: list[str],
    case_sensitive: bool,
    fixed_strings: bool,
    limit: int,
    char_limit: int,
    cancel_source=None,
    timeout_sec: float = RG_TIMEOUT_SEC,
    deadline_check_fn=deadline_expired,
) -> str:
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        compiled = re.compile(re.escape(query) if fixed_strings else query, flags)
    except re.error as exc:
        return json.dumps({"status": "error", "engine": "python", "error": f"invalid regex: {exc}"}, ensure_ascii=False)

    matches: list[dict] = []
    searched_files = 0
    deadline = time.monotonic() + timeout_sec

    def _finish(truncated: bool, reason: str, total: int | None, timed_out: bool = False) -> str:
        return _python_search_success(
            root=root,
            query=query,
            fixed_strings=fixed_strings,
            case_sensitive=case_sensitive,
            searched_files=searched_files,
            matches=matches,
            truncated=truncated,
            truncation_reason=reason,
            char_limit=char_limit,
            total_matches=total,
            timed_out=timed_out,
        )

    for file_path in iter_files_fallback(root):
        raise_if_cancel_requested(cancel_source)
        if deadline_check_fn(deadline):
            return _finish(True, "timeout", None, timed_out=True)
        rel_path = safe_relpath(file_path, root)
        if not path_allowed(rel_path, include_globs, exclude_globs):
            continue
        searched_files += 1
        try:
            with open(file_path, "r", encoding="utf-8", errors="replace") as handle:
                for line_no, line in enumerate(handle, start=1):
                    raise_if_cancel_requested(cancel_source)
                    if deadline_check_fn(deadline):
                        return _finish(True, "timeout", None, timed_out=True)
                    if compiled.search(line):
                        match = {
                            "file_path": file_path,
                            "relative_path": rel_path,
                            "line": line_no,
                            "match": line.strip()[:400],
                        }
                        if not can_append_budgeted(matches, match, char_limit=char_limit):
                            return _finish(True, "output_char_limit", None)
                        matches.append(match)
                        if len(matches) >= limit:
                            return _finish(True, "max_results", None)
        except Exception:
            continue
    return _finish(False, "", len(matches))


def list_files_with_python(
    *,
    root: str,
    include_globs: list[str],
    exclude_globs: list[str],
    limit: int,
    char_limit: int,
    cancel_source=None,
    timeout_sec: float = RG_TIMEOUT_SEC,
    deadline_check_fn=deadline_expired,
) -> str:
    matches: list[dict] = []
    scanned_files = 0
    deadline = time.monotonic() + timeout_sec
    for file_path in iter_files_fallback(root):
        raise_if_cancel_requested(cancel_source)
        if deadline_check_fn(deadline):
            return _python_list_success(
                root=root,
                scanned_files=scanned_files,
                matches=matches,
                truncated=True,
                truncation_reason="timeout",
                char_limit=char_limit,
                timed_out=True,
            )
        rel_path = safe_relpath(file_path, root)
        if not path_allowed(rel_path, include_globs, exclude_globs):
            continue
        scanned_files += 1
        match = {"file_path": file_path, "relative_path": rel_path}
        if not can_append_budgeted(matches, match, char_limit=char_limit):
            return _python_list_success(
                root=root,
                scanned_files=scanned_files,
                matches=matches,
                truncated=True,
                truncation_reason="output_char_limit",
                char_limit=char_limit,
            )
        matches.append(match)
        if len(matches) >= limit:
            return _python_list_success(
                root=root,
                scanned_files=scanned_files,
                matches=matches,
                truncated=True,
                truncation_reason="max_results",
                char_limit=char_limit,
            )
    return _python_list_success(
        root=root,
        scanned_files=scanned_files,
        matches=matches,
        truncated=False,
        truncation_reason="",
        char_limit=char_limit,
    )
