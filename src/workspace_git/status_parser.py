from __future__ import annotations

from dataclasses import dataclass

from .contracts import GitStatusEntry


@dataclass
class ParsedPorcelainStatus:
    branch: str = ""
    upstream: str = ""
    ahead: int = 0
    behind: int = 0
    detached: bool = False
    has_commits: bool = True
    entries: list[GitStatusEntry] | None = None


def parse_porcelain_v2_z(raw: bytes) -> ParsedPorcelainStatus:
    result = ParsedPorcelainStatus(entries=[])
    tokens = raw.split(b"\x00")
    index = 0
    total = len(tokens)

    while index < total:
        token = tokens[index]
        index += 1
        if not token:
            continue
        line = token.decode("utf-8", errors="replace")

        if line.startswith("# "):
            _parse_header_line(line, result)
            continue

        record_type = line[0]
        if record_type == "1":
            parts = line.split(" ", 8)
            if len(parts) < 9:
                continue
            xy = parts[1]
            path = parts[8]
            result.entries.append(_make_entry(path, None, xy[0], xy[1], conflicted=False))
        elif record_type == "2":
            parts = line.split(" ", 9)
            if len(parts) < 10:
                continue
            xy = parts[1]
            path = parts[9]
            orig_path: str | None = None
            if index < total:
                orig_path = tokens[index].decode("utf-8", errors="replace")
                index += 1
            result.entries.append(_make_entry(path, orig_path, xy[0], xy[1], conflicted=False))
        elif record_type == "u":
            parts = line.split(" ", 10)
            if len(parts) < 11:
                continue
            xy = parts[1]
            path = parts[10]
            result.entries.append(_make_entry(path, None, xy[0], xy[1], conflicted=True))
        elif record_type == "?":
            if len(line) > 2 and line[1] == " ":
                path = line[2:]
                result.entries.append(
                    GitStatusEntry(
                        path=path,
                        original_path=None,
                        index_status="?",
                        worktree_status="?",
                        staged=False,
                        unstaged=False,
                        untracked=True,
                        conflicted=False,
                    )
                )

    result.entries.sort(key=lambda item: item.path.casefold())
    return result


def _parse_header_line(line: str, result: ParsedPorcelainStatus) -> None:
    if line.startswith("# branch.oid "):
        oid = line[len("# branch.oid "):].strip()
        if oid == "(initial)":
            result.has_commits = False
    elif line.startswith("# branch.head "):
        head = line[len("# branch.head "):].strip()
        if head == "(detached)":
            result.detached = True
            result.branch = "(detached)"
        else:
            result.branch = head
    elif line.startswith("# branch.upstream "):
        result.upstream = line[len("# branch.upstream "):].strip()
    elif line.startswith("# branch.ab "):
        parts = line[len("# branch.ab "):].strip().split()
        for part in parts:
            if part.startswith("+") and part[1:].isdigit():
                result.ahead = int(part[1:])
            elif part.startswith("-") and part[1:].isdigit():
                result.behind = int(part[1:])


def _make_entry(
    path: str,
    original_path: str | None,
    index_code: str,
    worktree_code: str,
    *,
    conflicted: bool,
) -> GitStatusEntry:
    idx = index_code if index_code != "." else " "
    wt = worktree_code if worktree_code != "." else " "
    return GitStatusEntry(
        path=path,
        original_path=original_path,
        index_status=idx,
        worktree_status=wt,
        staged=(not conflicted) and idx != " ",
        unstaged=(not conflicted) and wt != " ",
        untracked=False,
        conflicted=conflicted,
    )


def is_binary_bytes(sample: bytes) -> bool:
    return b"\x00" in sample[:8192]


def build_untracked_unified_diff(rel_path: str, text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]
    line_count = len(lines)
    header = [
        f"diff --git a/{rel_path} b/{rel_path}",
        "new file mode 100644",
        "--- /dev/null",
        f"+++ b/{rel_path}",
    ]
    if line_count == 0:
        return "\n".join(header)
    header.append(f"@@ -0,0 +1,{line_count} @@")
    header.extend(f"+{line}" for line in lines)
    return "\n".join(header)
