"""Ripgrep-compatible file search and file listing tool entrypoints."""
from __future__ import annotations

import json
import os
import shutil

from functions.rg_search_python import (
    DEFAULT_SKIP_DIRS,
    RG_JSON_BUDGET_OVERHEAD,
    RG_LIST_FILES_OUTPUT_CHAR_LIMIT,
    RG_SEARCH_OUTPUT_CHAR_LIMIT,
    RG_STOP_WAIT_SEC,
    RG_TIMEOUT_SEC,
    RG_TOOL_TIMEOUT_SEC,
    bounded_json_dumps,
    build_list_files_broad_scan_block,
    can_append_budgeted,
    canonical_glob,
    deadline_expired,
    is_broad_glob,
    is_broad_glob_set,
    is_broad_unreal_content_glob,
    is_unreal_project_root,
    iter_files_fallback,
    json_item_chars,
    list_files_with_python,
    match_any_glob,
    narrow_query_suggestions,
    normalize_globs,
    normalize_rel_path,
    path_allowed,
    resolve_limit,
    safe_relpath,
    search_with_python,
)
from functions.rg_search_rg import (
    RG_LINE_RE,
    append_rg_globs,
    list_files_with_rg,
    parse_rg_line,
    run_rg_stream_lines,
    search_with_rg,
    terminate_process,
)
from functions.tool_output_limits import resolve_tool_result_char_limit
from src.runtime_cancellation import CancellationRequested, cancel_source_from_agent
from src.runtime_context.agent_environment_context import (
    resolve_agent_relative_path,
    resolve_agent_working_directory,
)

rg_search_text_declaration = {
    "type": "function",
    "function": {
        "name": "rg_search_text",
        "description": "Search text in project files with ripgrep semantics (rg). Use specific queries and narrow include_globs when possible. If a remembered path is stale, search the filename or symbol across the working root instead of guessing a replacement path.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Query text or regex pattern to search."},
                "project_root": {
                    "type": "string",
                    "description": "Project root directory. Defaults to current working directory.",
                },
                "include_globs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional narrow include globs, e.g. ['src/**/*.py', 'tests/**/*.py']. Avoid broad project-wide globs.",
                },
                "exclude_globs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional exclude globs, e.g. ['dist/**', 'build/**'].",
                },
                "case_sensitive": {"type": "boolean", "description": "Case-sensitive search (default false).", "default": False},
                "fixed_strings": {
                    "type": "boolean",
                    "description": "Treat query as literal text instead of regex (default true).",
                    "default": True,
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum matches to return (1-5000, default 200).",
                    "default": 200,
                },
            },
            "required": ["query"],
        },
    },
}

rg_list_files_declaration = {
    "type": "function",
    "function": {
        "name": "rg_list_files",
        "description": "List project files with ripgrep semantics (rg --files). Use only with a target directory or filename/type pattern, not for whole-project inventories. To recover a stale path, use a basename glob such as ['**/DesktopWorkspace.vue'].",
        "parameters": {
            "type": "object",
            "properties": {
                "project_root": {
                    "type": "string",
                    "description": "Project root directory. Defaults to current working directory.",
                },
                "include_globs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Required narrow include globs, e.g. ['src/**/*.ts', 'Config/**', '*Service.py']. Broad patterns are blocked.",
                },
                "exclude_globs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional exclude globs, e.g. ['node_modules/**', 'dist/**'].",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum files to return (1-20000, default 2000).",
                    "default": 2000,
                },
            },
        },
    },
}


def resolve_root(project_root, *, agent=None):
    if isinstance(project_root, str) and project_root.strip():
        root = resolve_agent_relative_path(project_root.strip(), agent)
    else:
        root = resolve_agent_working_directory(agent)
    root = os.path.abspath(root)
    return root if os.path.isdir(root) else None


def resolve_root_label(project_root, agent=None):
    if isinstance(project_root, str) and project_root.strip():
        return project_root.strip()
    return resolve_agent_working_directory(agent)


def rg_search_text(
    query,
    project_root=None,
    include_globs=None,
    exclude_globs=None,
    case_sensitive=False,
    fixed_strings=True,
    max_results=200,
    agent=None,
):
    try:
        if not isinstance(query, str) or not query.strip():
            return json.dumps({"status": "error", "error": "query is required"}, ensure_ascii=False)
        root = resolve_root(project_root, agent=agent)
        if not root:
            return json.dumps(
                {"status": "error", "error": f"project_root not found: {resolve_root_label(project_root, agent)}"},
                ensure_ascii=False,
            )
        inc = normalize_globs(include_globs)
        exc = normalize_globs(exclude_globs)
        limit = resolve_limit(max_results, default_value=200, hard_max=5000)
        char_limit = resolve_tool_result_char_limit(agent, RG_SEARCH_OUTPUT_CHAR_LIMIT)
        rg_path = shutil.which("rg")
        cancel_source = cancel_source_from_agent(agent)
        if rg_path:
            return search_with_rg(
                rg_path=rg_path,
                root=root,
                query=query.strip(),
                include_globs=inc,
                exclude_globs=exc,
                case_sensitive=bool(case_sensitive),
                fixed_strings=bool(fixed_strings),
                limit=limit,
                char_limit=char_limit,
                cancel_source=cancel_source,
                run_stream_fn=run_rg_stream_lines,
                timeout_sec=RG_TIMEOUT_SEC,
            )
        return search_with_python(
            root=root,
            query=query.strip(),
            include_globs=inc,
            exclude_globs=exc,
            case_sensitive=bool(case_sensitive),
            fixed_strings=bool(fixed_strings),
            limit=limit,
            char_limit=char_limit,
            cancel_source=cancel_source,
            timeout_sec=RG_TIMEOUT_SEC,
            deadline_check_fn=deadline_expired,
        )
    except CancellationRequested as exc_err:
        return json.dumps({"status": "stopped", "error": str(exc_err)}, ensure_ascii=False)
    except Exception as exc_err:
        return json.dumps({"status": "exception", "error": str(exc_err)}, ensure_ascii=False)


def rg_list_files(
    project_root=None,
    include_globs=None,
    exclude_globs=None,
    max_results=2000,
    agent=None,
):
    try:
        root = resolve_root(project_root, agent=agent)
        if not root:
            return json.dumps(
                {"status": "error", "error": f"project_root not found: {resolve_root_label(project_root, agent)}"},
                ensure_ascii=False,
            )
        inc = normalize_globs(include_globs)
        exc = normalize_globs(exclude_globs)
        limit = resolve_limit(max_results, default_value=2000, hard_max=20000)
        block_payload = build_list_files_broad_scan_block(root=root, include_globs=inc, max_results=limit)
        if block_payload is not None:
            return json.dumps(block_payload, ensure_ascii=False)
        char_limit = resolve_tool_result_char_limit(agent, RG_LIST_FILES_OUTPUT_CHAR_LIMIT)
        rg_path = shutil.which("rg")
        cancel_source = cancel_source_from_agent(agent)
        if rg_path:
            return list_files_with_rg(
                rg_path=rg_path,
                root=root,
                include_globs=inc,
                exclude_globs=exc,
                limit=limit,
                char_limit=char_limit,
                cancel_source=cancel_source,
                run_stream_fn=run_rg_stream_lines,
                timeout_sec=RG_TIMEOUT_SEC,
            )
        return list_files_with_python(
            root=root,
            include_globs=inc,
            exclude_globs=exc,
            limit=limit,
            char_limit=char_limit,
            cancel_source=cancel_source,
            timeout_sec=RG_TIMEOUT_SEC,
            deadline_check_fn=deadline_expired,
        )
    except CancellationRequested as exc_err:
        return json.dumps({"status": "stopped", "error": str(exc_err)}, ensure_ascii=False)
    except Exception as exc_err:
        return json.dumps({"status": "exception", "error": str(exc_err)}, ensure_ascii=False)


for _tool in (rg_search_text, rg_list_files):
    _tool.tool_timeout_seconds = RG_TOOL_TIMEOUT_SEC
    _tool.tool_cooperative_cancellation = True
