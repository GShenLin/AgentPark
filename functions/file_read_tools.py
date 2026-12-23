import json
import os

from functions.tool_output_limits import resolve_tool_result_char_limit
from src.runtime_context.agent_environment_context import resolve_agent_relative_path
from src.runtime_cancellation import CancellationRequested, cancel_source_from_agent, raise_if_cancel_requested


_READ_FILE_MAX_CHARS = 20000
_READ_FILE_METADATA_RESERVE_CHARS = 1200
_STREAM_CHUNK_CHARS = 16384


def _stream_lines_bounded(
    handle,
    *,
    start_line: int,
    end_line: int | None,
    content_char_limit: int,
    cancel_source,
) -> tuple[list[str], int, int, bool, int | None, bool, bool]:
    """Stream lines in fixed chunks so huge single-line files never load into RAM.

    Returns:
        (selected_lines, total_lines_seen, read_end_line, output_truncated,
         next_start_line, single_line_exceeded, total_lines_partial)
    """
    line_no = 1
    selected_lines: list[str] = []
    selected_chars = 0
    output_truncated = False
    next_start_line: int | None = None
    single_line_exceeded = False
    total_lines_partial = False
    seen_any_char = False
    cur_line_parts: list[str] = []
    cur_line_chars = 0
    done_reading = False

    def _flush_selected_line(text: str, current_no: int) -> bool:
        nonlocal selected_chars, output_truncated, next_start_line, single_line_exceeded
        if selected_chars + len(text) > content_char_limit:
            remaining = content_char_limit - selected_chars
            if remaining > 0:
                selected_lines.append(text[:remaining])
                selected_chars += remaining
            output_truncated = True
            next_start_line = current_no + 1
            if current_no == start_line and len(selected_lines) <= 1 and len(text) > content_char_limit:
                single_line_exceeded = True
            return False
        selected_lines.append(text)
        selected_chars += len(text)
        return True

    while not done_reading:
        raise_if_cancel_requested(cancel_source)
        chunk = handle.read(_STREAM_CHUNK_CHARS)
        if not chunk:
            break
        seen_any_char = True
        pos = 0
        chunk_len = len(chunk)

        # Fast-skip chunks strictly before start_line using C-speed newline count.
        if line_no < start_line:
            needed = start_line - line_no
            nl_count = chunk.count("\n")
            if nl_count < needed:
                line_no += nl_count
                continue
            for _ in range(needed):
                pos = chunk.find("\n", pos) + 1
            line_no = start_line

        while pos < chunk_len:
            if end_line is not None and line_no > end_line:
                done_reading = True
                total_lines_partial = True
                break
            nl = chunk.find("\n", pos)
            if nl != -1:
                piece = chunk[pos:nl + 1]
                pos = nl + 1
                if cur_line_parts:
                    cur_line_parts.append(piece)
                    full_line = "".join(cur_line_parts)
                    cur_line_parts.clear()
                    cur_line_chars = 0
                else:
                    full_line = piece
                if not _flush_selected_line(full_line, line_no):
                    done_reading = True
                    total_lines_partial = True
                    break
                line_no += 1
            else:
                piece = chunk[pos:]
                pos = chunk_len
                remaining = content_char_limit - selected_chars - cur_line_chars
                if len(piece) > remaining:
                    if remaining > 0:
                        cur_line_parts.append(piece[:remaining])
                    full_line = "".join(cur_line_parts)
                    cur_line_parts.clear()
                    cur_line_chars = 0
                    if full_line:
                        selected_lines.append(full_line)
                        selected_chars += len(full_line)
                    output_truncated = True
                    next_start_line = line_no + 1
                    if line_no == start_line and len(selected_lines) <= 1:
                        single_line_exceeded = True
                    done_reading = True
                    total_lines_partial = True
                    break
                cur_line_parts.append(piece)
                cur_line_chars += len(piece)

    if cur_line_parts and not done_reading:
        if end_line is None or line_no <= end_line:
            _flush_selected_line("".join(cur_line_parts), line_no)
        cur_line_parts.clear()

    if not seen_any_char:
        total_lines = 0
    elif total_lines_partial:
        total_lines = line_no
    else:
        # If file ended with '\n', line_no was incremented past the last line.
        total_lines = line_no - 1 if (not selected_lines or selected_lines[-1].endswith("\n")) and line_no > 1 else line_no

    if selected_lines:
        read_end = start_line + len(selected_lines) - 1
    else:
        read_end = min(total_lines, start_line) if total_lines else start_line
    if end_line is not None:
        read_end = min(read_end, end_line)
    return (
        selected_lines,
        total_lines,
        read_end,
        output_truncated,
        next_start_line,
        single_line_exceeded,
        total_lines_partial,
    )


def read_file(file_path, start_line=1, end_line=None, agent=None):
    """
    Reads a file from the local filesystem with bounded streaming so giant single-line files never OOM.
    """
    try:
        if not isinstance(file_path, str) or not file_path.strip():
            return json.dumps({"file_path": file_path, "error": "Invalid file_path", "status": "error"})
        target = resolve_agent_relative_path(file_path, agent=agent)
        if not os.path.exists(target):
            basename = os.path.basename(target)
            return json.dumps({
                "file_path": target,
                "error": "File not found",
                "status": "error",
                "next_action": (
                    "Use rg_list_files from the working root with "
                    f"include_globs=['**/{basename}'] to locate a moved file."
                ),
            }, ensure_ascii=False)

        try:
            start_line = int(start_line)
        except Exception:
            start_line = 1
        if start_line < 1:
            start_line = 1

        if end_line is not None:
            try:
                end_line = int(end_line)
            except Exception:
                end_line = None
            if isinstance(end_line, int) and end_line < start_line:
                end_line = start_line

        result_char_limit = resolve_tool_result_char_limit(agent, _READ_FILE_MAX_CHARS)
        content_char_limit = max(1, result_char_limit - _READ_FILE_METADATA_RESERVE_CHARS)
        cancel_source = cancel_source_from_agent(agent)

        with open(target, "r", encoding="utf-8", errors="replace") as f:
            (
                selected_lines,
                total_lines,
                read_end,
                output_truncated,
                next_start_line,
                single_line_exceeded,
                total_lines_partial,
            ) = _stream_lines_bounded(
                f,
                start_line=start_line,
                end_line=end_line,
                content_char_limit=content_char_limit,
                cancel_source=cancel_source,
            )

        from functions.file_read_guard import record_file_read
        record_file_read(agent, target)
        content = "".join(selected_lines)
        if output_truncated:
            content += "\n...(truncated)...\n"

        payload = {
            "file_path": target,
            "content": content,
            "total_lines": total_lines,
            "read_lines": f"{start_line}-{read_end}",
            "status": "success",
        }
        if total_lines_partial:
            payload["total_lines_partial"] = True
        if output_truncated:
            payload["output_truncated"] = True
            payload["output_char_limit"] = result_char_limit
            payload["next_start_line"] = next_start_line
        if single_line_exceeded:
            payload["single_line_exceeded_limit"] = True
            payload["next_action"] = (
                f"Line {start_line} alone exceeded {content_char_limit} chars (likely minified/single-line data). "
                "Use rg_search_text or targeted inspection instead of reading the full line."
            )
        return json.dumps(payload, ensure_ascii=False)

    except CancellationRequested as e:
        return json.dumps({"file_path": file_path, "error": str(e), "status": "stopped"}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"file_path": file_path, "error": str(e), "status": "exception"}, ensure_ascii=False)


read_file_declaration = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": "Read text content from a file, with optional line range and bounded streaming truncation. For local images, including images referenced in Markdown, use view_image to see their contents.",
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Absolute path to the file",
                },
                "start_line": {
                    "type": "integer",
                    "description": "Start line number (1-based, default: 1)",
                    "default": 1,
                },
                "end_line": {
                    "type": "integer",
                    "description": "End line number (optional, default: end of file)",
                },
            },
            "required": ["file_path"],
        },
    },
}
