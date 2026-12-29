from __future__ import annotations

from datetime import datetime, timezone
import re

from .contracts import GitWorkspaceError, PerforceConnectionConfig


_P4_CL_RE = re.compile(r"^@?(\d+)$")


def p4_base_args(p4_config: PerforceConnectionConfig | None) -> list[str]:
    args: list[str] = []
    if p4_config:
        if p4_config.p4port.strip():
            args.extend(["-p", p4_config.p4port.strip()])
        if p4_config.p4user.strip():
            args.extend(["-u", p4_config.p4user.strip()])
        if p4_config.p4client.strip():
            args.extend(["-c", p4_config.p4client.strip()])
    return args


def parse_ztag_records(stdout: str) -> list[dict[str, str]]:
    records: list[dict[str, str]] = []
    current: dict[str, str] = {}
    last_key: str | None = None
    for raw_line in stdout.replace("\r\n", "\n").split("\n"):
        if not raw_line.strip():
            if current:
                records.append(current)
                current = {}
                last_key = None
            continue
        if raw_line.startswith("... "):
            rest = raw_line[4:]
            key, sep, value = rest.partition(" ")
            current[key] = value if sep else ""
            last_key = key
        elif last_key is not None:
            current[last_key] = f"{current[last_key]}\n{raw_line}"
    if current:
        records.append(current)
    return records


def parse_p4_changelist(commit: str) -> str:
    cleaned = str(commit or "").strip()
    match = _P4_CL_RE.fullmatch(cleaned)
    if not match:
        raise GitWorkspaceError(f"Invalid Perforce changelist: {commit}")
    return match.group(1)


def p4_action_to_code(action: str) -> str:
    lowered = action.strip().lower()
    if lowered in {"add", "branch", "import"}:
        return "A"
    if lowered in {"delete", "move/delete", "purge"}:
        return "D"
    if lowered in {"move/add"}:
        return "R"
    return "M"


def client_file_to_rel_path(client_file: str, client_name: str) -> str:
    prefix = f"//{client_name}/"
    if client_file.startswith(prefix):
        return client_file[len(prefix) :].replace("\\", "/")
    return client_file.lstrip("/").replace("\\", "/")


def epoch_to_iso(raw_epoch: str) -> str:
    try:
        ts = int(raw_epoch.strip())
    except (TypeError, ValueError):
        return ""
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def split_p4_desc(desc: str) -> tuple[str, str]:
    lines = desc.replace("\r\n", "\n").strip().split("\n")
    subject = lines[0].strip() if lines else ""
    body = "\n".join(lines[1:]).strip() if len(lines) > 1 else ""
    return subject or "(no description)", body


def normalize_p4_unified_diff(raw_diff: str, rel_path: str) -> str:
    lines = raw_diff.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    injected_header = False
    for line in lines:
        if line.startswith("==== ") and line.endswith(" ===="):
            out.append(f"--- a/{rel_path}")
            out.append(f"+++ b/{rel_path}")
            injected_header = True
            continue
        out.append(line)
    if not injected_header and any(line.startswith("@@ ") for line in out):
        return f"--- a/{rel_path}\n+++ b/{rel_path}\n" + "\n".join(out)
    return "\n".join(out)
